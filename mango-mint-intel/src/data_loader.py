import requests
from bs4 import BeautifulSoup
import logging

# setup logging dasar
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def load_release_notes():
    """
    mengambil dan mem-parsing release notes dari halaman github langflow.
    
    returns:
        list: daftar dictionary, setiap dictionary berisi 'title' dan 'content'.
    """
    url = "https://github.com/langflow-ai/langflow/releases"
    headers = {
        'user-agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }
    
    release_notes = []
    
    try:
        logging.info(f"mengambil data dari {url}")
        response = requests.get(url, headers=headers)
        response.raise_for_status()  # akan error jika status code bukan 2xx
        
        soup = BeautifulSoup(response.content, 'lxml')
        
        # setiap rilis ada di dalam div dengan kelas 'release'
        releases = soup.find_all('div', class_='release')
        
        if not releases:
            logging.warning("tidak ada elemen rilis yang ditemukan. periksa struktur html halaman.")
            return []

        logging.info(f"menemukan {len(releases)} rilis.")

        for release in releases:
            # judul rilis ada di dalam tag 'a' di dalam h2
            title_tag = release.find('h2', class_='sr-only').find_next('a')
            if not title_tag:
                continue
            
            title = title_tag.text.strip()
            
            # konten rilis ada di dalam div dengan kelas 'markdown-body'
            content_body = release.find('div', class_='markdown-body')
            if not content_body:
                continue
                
            content = content_body.get_text(separator='\n', strip=True)
            
            release_notes.append({
                "title": title,
                "content": content
            })
            
    except requests.exceptions.RequestException as e:
        logging.error(f"gagal mengambil data dari url: {e}")
        return []
        
    logging.info(f"berhasil memuat {len(release_notes)} catatan rilis.")
    return release_notes

