from langchain_openai import ChatOpenAI
from langchain.prompts import PromptTemplate
from langchain.chains.llm import LLMChain
import logging

# setup logging dasar
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def generate_summary(release_notes_content: str, period: str = "mingguan"):
    """
    menghasilkan ringkasan dari konten release notes menggunakan llm.
    
    args:
        release_notes_content (str): gabungan teks dari semua release notes.
        period (str): periode ringkasan (misal: 'mingguan', 'bulanan').
        
    returns:
        str: teks ringkasan dalam format markdown.
    """
    
    # template prompt yang dirancang untuk membuat ringkasan internal
    template = """
    anda adalah seorang penulis teknis ahli yang bertugas membuat ringkasan internal untuk tim.
    buat ringkasan {period} yang jelas dan ringkas dari catatan rilis berikut.
    fokus pada tiga bagian utama: "fitur baru", "perubahan besar", dan "perbaikan bug penting".
    gunakan format markdown dengan header yang jelas untuk setiap bagian.
    jika tidak ada informasi untuk suatu bagian, tulis "tidak ada update signifikan".

    konten catatan rilis:
    ---
    {content}
    ---
    """
    
    prompt = PromptTemplate(template=template, input_variables=["period", "content"])
    
    # inisialisasi model llm
    llm = ChatOpenAI(temperature=0.2, model_name="gpt-3.5-turbo")
    
    # buat chain untuk menghubungkan prompt dan llm
    chain = LLMChain(llm=llm, prompt=prompt)
    
    logging.info(f"membuat ringkasan {period}...")
    
    # jalankan chain untuk mendapatkan hasil
    summary = chain.run(period=period, content=release_notes_content)
    
    logging.info("ringkasan berhasil dibuat.")
    
    return summary
