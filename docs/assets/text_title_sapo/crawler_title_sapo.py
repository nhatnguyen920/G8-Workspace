"""Crawl mới Tuổi Trẻ: chỉ H1 + sapo, kiểm tra nhãn bằng breadcrumb.

python crawler_title_sapo.py
python crawler_title_sapo.py --target 450 --output tuoitre_title_sapo_20261123.csv

Không đọc CSV cũ, không lấy thân bài/H2, không ghi đè file kết quả đã tồn tại.
Nhật ký URL bị loại và manifest được lưu cùng tên CSV. Có checkpoint mỗi lô.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import threading
import time
import unicodedata
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
import pandas as pd
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

BASE = 'https://tuoitre.vn'
CATEGORIES = {
    'the-thao': (1209, {'/the-thao.htm'}),
    'giao-duc': (13, {'/giao-duc.htm'}),
    'suc-khoe': (12, {'/suc-khoe.htm'}),
    'khoa-hoc': (661, {'/khoa-hoc.htm', '/khoa-hoc-cong-nghe.htm'}),
    'giai-tri': (10, {'/giai-tri.htm'}),
}
LOCAL = threading.local()
VERSION = 'title-sapo-v1'

def now():
    return datetime.now(timezone.utc).isoformat()

def session():
    if not hasattr(LOCAL, 'session'):
        s = requests.Session()
        s.headers['User-Agent'] = 'Mozilla/5.0 (compatible; AcademicNewsDataset/1.0)'
        s.mount('https://', HTTPAdapter(max_retries=Retry(
            total=2, backoff_factor=1, status_forcelist=[429,500,502,503,504],respect_retry_after_header=True)))
        LOCAL.session = s
    return LOCAL.session

def request(url):
    r = session().get(url, timeout=(10,25))
    r.raise_for_status()
    if urlsplit(r.url).hostname != 'tuoitre.vn':
        raise ValueError('Redirect ra ngoài nguồn Tuổi Trẻ')
    return r

def key(text):
    return re.sub(r'\s+', ' ', unicodedata.normalize('NFC',text)).strip().casefold()

def extract_title_sapo(html, url, category, listing_url):
    soup = BeautifulSoup(html,'html.parser')
    title_node = soup.select_one('h1.detail-title, h1.article-title')
    sapo_node = soup.select_one('.detail-sapo')
    read = lambda node: re.sub(r'\s+',' ',node.get_text(' ',strip=True)).strip() if node else ''
    title, sapo = read(title_node), read(sapo_node)
    if not title or not sapo:
        raise ValueError('Thiếu H1 hoặc detail-sapo; không lấy metadata thay thế')
    crumb_paths = {urlsplit(urljoin(BASE,a['href'])).path for a in soup.select('.detail-cate a[href]')}
    if not crumb_paths & CATEGORIES[category][1]:
        raise ValueError('Breadcrumb không thuộc chuyên mục: '+repr(sorted(crumb_paths)))
    if key(title)==key(sapo):
        raise ValueError('Sapo trùng tiêu đề')
    published = soup.select_one('meta[property="article:published_time"]')
    return {'url':url,'category':category,'title':title,'sapo':sapo,'text':title+'\n'+sapo,
        'published_at':published.get('content','') if published else '', 'crawled_at_utc':now(),
        'listing_url':listing_url,'breadcrumb_paths':json.dumps(sorted(crumb_paths),ensure_ascii=False),
        'title_source':'h1','sapo_source':'.detail-sapo','extraction_version':VERSION,'crawl_status':'ok'}

def fetch(task):
    url, category, listing_url = task
    try:
        r = request(url)
        return extract_title_sapo(r.content,url,category,listing_url), None
    except (requests.RequestException,ValueError) as exc:
        return None, {'url':url,'category_requested':category,'reason':str(exc),'checked_at_utc':now()}
    finally:
        time.sleep(.15)

def atomic_csv(frame,path):
    temp=path.with_suffix(path.suffix+'.tmp')
    frame.to_csv(temp,index=False,encoding='utf-8-sig');temp.replace(path)

def crawl(output,target=450,max_pages=65,workers=4):
    output=Path(output)
    if output.exists():
        raise FileExistsError(f'{output} đã tồn tại; chọn tên mới để giữ kết quả.')
    output.parent.mkdir(parents=True,exist_ok=True)
    started=now(); rows=[]; audit=[]; seen_urls=set(); seen_text=set(); counts={}
    for category,(zone,_) in CATEGORIES.items():
        count=0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for page in range(1,max_pages+1):
                listing=f'{BASE}/timeline/{zone}/trang-{page}.htm'
                r=request(listing);soup=BeautifulSoup(r.content,'html.parser')
                tasks=[];page_seen=set()
                for a in soup.select('a[href]'):
                    url=urljoin(BASE,a['href']).split('#')[0].split('?')[0]
                    if (urlsplit(url).hostname!='tuoitre.vn' or not re.search(r'-\d{10,}\.htm$',url)
                            or url in page_seen or url in seen_urls):continue
                    page_seen.add(url);tasks.append((url,category,listing))
                if not tasks:
                    print(category,'không còn URL mới tại trang',page,flush=True)
                    break
                # Không tải hàng trăm URL chưa cần: xử lý mỗi trang, dừng khi đủ quota.
                for row,error in pool.map(fetch,tasks):
                    if error:audit.append(error);continue
                    if count>=target:continue
                    text_key=key(row['text'])
                    if row['url'] in seen_urls or text_key in seen_text:
                        audit.append({'url':row['url'],'category_requested':category,
                            'reason':'Trùng URL hoặc title+sapo chuẩn hóa NFC/casefold','checked_at_utc':now()});continue
                    rows.append(row);seen_urls.add(row['url']);seen_text.add(text_key);count+=1
                atomic_csv(pd.DataFrame(rows),output)
                if audit:atomic_csv(pd.DataFrame(audit),output.with_suffix('.audit.csv'))
                print(f'{category}: {count}/{target}; trang {page}; tổng {len(rows)}',flush=True)
                if count>=target:break
                time.sleep(.3)
        counts[category]=count
    frame=pd.DataFrame(rows)
    manifest={'source':BASE,'started_at_utc':started,'finished_at_utc':now(),'extraction_version':VERSION,
        'target_per_category':target,'rows':len(frame),'counts':counts,'columns':frame.columns.tolist(),
        'sha256':hashlib.sha256(output.read_bytes()).hexdigest(),'input_text':'title + newline + sapo',
        'sampling':'Latest category timeline pages, category verified by article breadcrumb; quota sampling',
        'new_http_collection':True,'old_csv_used':False,'rejected':len(audit),
        'published_min':frame.published_at.min(),'published_max':frame.published_at.max(),
        'missing_target':{c:target-v for c,v in counts.items() if v<target}}
    output.with_suffix('.manifest.json').write_text(json.dumps(manifest,ensure_ascii=False,indent=2)+'\n')
    print(json.dumps(manifest,ensure_ascii=False,indent=2),flush=True)
    if any(v<target for v in counts.values()):raise RuntimeError('Một số chuyên mục chưa đủ quota; xem manifest.')
    return frame

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',default='tuoitre_title_sapo_20261123.csv')
    p.add_argument('--target',type=int,default=450)
    p.add_argument('--max-pages',type=int,default=65)
    p.add_argument('--workers',type=int,default=4)
    a=p.parse_args()
    if min(a.target,a.max_pages,a.workers)<1:p.error('Các tham số số phải dương.')
    crawl(a.output,a.target,a.max_pages,a.workers)

if __name__=='__main__':main()
