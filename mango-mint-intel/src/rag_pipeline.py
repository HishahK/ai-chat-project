from langchain_community.vectorstores import Chroma
from langchain_community.embeddings import HuggingFaceEmbeddings
from langchain.text_splitter import RecursiveCharacterTextSplitter
from langchain.schema import Document
import logging

# setup logging dasar
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')

def setup_vector_db(release_notes: list):
    """
    membuat dan menyimpan vector database dari release notes menggunakan chroma.
    
    args:
        release_notes (list): daftar dictionary dari data_loader.
        
    returns:
        Chroma: instance vector store chroma yang sudah diisi data.
    """
    if not release_notes:
        logging.warning("tidak ada release notes untuk diproses. mengembalikan none.")
        return None

    # ubah data mentah menjadi format Document yang dipahami langchain
    documents = [
        Document(
            page_content=f"release: {note['title']}\n\n{note['content']}",
            metadata={"source": note['title']}
        ) for note in release_notes
    ]
    
    # bagi dokumen menjadi bagian-bagian (chunks) yang lebih kecil
    text_splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
    docs = text_splitter.split_documents(documents)
    
    logging.info(f"membagi {len(documents)} dokumen menjadi {len(docs)} chunks.")
    
    # inisialisasi model embedding (berjalan secara lokal)
    logging.info("menginisialisasi model embedding...")
    embeddings = HuggingFaceEmbeddings(model_name="all-MiniLM-L6-v2")
    
    # buat vector store dari chunks dan simpan
    logging.info("membuat vector database. proses ini mungkin memakan waktu beberapa saat...")
    vector_db = Chroma.from_documents(documents=docs, embedding=embeddings)
    logging.info("vector database berhasil dibuat.")
    
    return vector_db

def get_retriever(vector_db):
    """
    mendapatkan retriever dari vector database yang sudah ada.
    
    args:
        vector_db (Chroma): instance vector store chroma.
        
    returns:
        retriever: objek retriever yang siap digunakan untuk pencarian.
    """
    if vector_db is None:
        return None
    # konfigurasikan retriever untuk mencari 4 dokumen paling relevan
    return vector_db.as_retriever(search_kwargs={'k': 4})

