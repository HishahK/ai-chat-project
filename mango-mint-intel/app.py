import streamlit as st
import os
from dotenv import load_dotenv

# impor fungsi dari modul lokal
from src.data_loader import load_release_notes
from src.rag_pipeline import setup_vector_db, get_retriever
from src.summarizer import generate_summary

# impor komponen langchain untuk chain q&a
from langchain_openai import ChatOpenAI
from langchain.prompts import ChatPromptTemplate
from langchain.schema.runnable import RunnablePassthrough
from langchain.schema.output_parser import StrOutputParser

# muat variabel lingkungan dari file .env
load_dotenv()

# fungsi untuk memuat data dan membuat index (dengan cache)
@st.cache_resource
def load_and_index_data():
    """
    memuat data release notes dan membuat vector db.
    hasilnya di-cache oleh streamlit untuk performa.
    """
    with st.spinner("memuat dan mengindeks catatan rilis... ini hanya dilakukan sekali."):
        notes = load_release_notes()
        if not notes:
            st.error("gagal memuat catatan rilis. periksa koneksi atau sumber data.")
            return None
        vector_db = setup_vector_db(notes)
        return vector_db

# setup ui aplikasi 
st.set_page_config(page_title="Mango Mint Intel", layout="wide")

st.title("Mango Mint Intel: Asisten Release Notes")
st.markdown("solusi cerdas untuk memahami update fitur tanpa harus membaca teks panjang.")

# periksa ketersediaan api key
if not os.getenv("OPENAI_API_KEY"):
    st.error("openai api key tidak ditemukan. harap buat file .env dan tambahkan OPENAI_API_KEY anda.")
else:
    # muat data dan vector db
    vector_db = load_and_index_data()

    if vector_db:
        # buat dua tab untuk fungsionalitas yang berbeda
        tab_qa, tab_summary = st.tabs(["Tanya Jawab (Q&A)", "Ringkasan Otomatis"])

        with tab_qa:
            st.header("Tanya Jawab Interaktif")
            st.write("ajukan pertanyaan tentang rilis terbaru di sini.")

            # template prompt untuk rag
            rag_template = """
            jawab pertanyaan hanya berdasarkan konteks berikut.
            jika jawaban tidak ada dalam konteks, katakan "saya tidak menemukan informasi tentang itu di catatan rilis".

            konteks:
            {context}

            pertanyaan: {question}
            """
            rag_prompt = ChatPromptTemplate.from_template(rag_template)
            
            # inisialisasi model llm untuk q&a
            llm = ChatOpenAI(temperature=0, model_name="gpt-3.5-turbo")
            retriever = get_retriever(vector_db)

            # bangun RAG chain menggunakan langchain expression language (lcel)
            rag_chain = (
                {"context": retriever, "question": RunnablePassthrough()}
                | rag_prompt
                | llm
                | StrOutputParser()
            )

            # input dari pengguna
            question = st.text_input("contoh: 'apa saja fitur baru di versi 0.6.0?'", key="qa_input")

            if question:
                with st.spinner("mencari jawaban..."):
                    answer = rag_chain.invoke(question)
                    st.success("jawaban ditemukan:")
                    st.markdown(answer)

        with tab_summary:
            st.header("Generator Ringkasan Otomatis")
            st.write("buat ringkasan dari semua catatan rilis yang telah dimuat.")

            if st.button("Buat Ringkasan Sekarang"):
                with st.spinner("sedang membuat ringkasan... ini mungkin butuh waktu."):
                    # ambil semua konten untuk diringkas
                    all_notes = load_release_notes()
                    full_content = "\n\n---\n\n".join(
                        [f"judul: {note['title']}\n{note['content']}" for note in all_notes]
                    )
                    
                    summary = generate_summary(full_content, period="keseluruhan")
                    
                    # simpan ringkasan ke file
                    summary_filename = "generated_summaries/ringkasan_terbaru.md"
                    os.makedirs("generated_summaries", exist_ok=True)
                    with open(summary_filename, "w", encoding="utf-8") as f:
                        f.write(summary)

                    st.success(f"ringkasan berhasil dibuat dan disimpan di `{summary_filename}`")
                    st.markdown("### Hasil Ringkasan:")
                    st.markdown(summary)
