
import os
from fastapi import FastAPI, Request, HTTPException

app = FastAPI(title="API Crawling MBG")


@app.get("/")
def home():
    return {
        "status": "online",
        "message": "API Crawling MBG siap digunakan",
    }


@app.post("/run-crawling")
def trigger_etl(request: Request):

    # Ambil API key dari kedua kemungkinan nama header
    x_api_key = (
        request.headers.get("x-api-key")
        or request.headers.get("x_api_key")
    )

    secret_api_key = os.getenv("SECRET_API_KEY")

    if not secret_api_key:
        raise HTTPException(
            status_code=500,
            detail="SECRET_API_KEY belum dikonfigurasi di Vercel",
        )

    if x_api_key != secret_api_key:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Invalid API Key",
        )

    try:
        # Import ETL hanya ketika endpoint dipanggil
        from crawling_mbg import jalankan_etl

        ringkasan = jalankan_etl()

        return {
            "status": "success",
            "message": "Pipeline crawling MBG berhasil dieksekusi!",
            "data": ringkasan,
        }

    except Exception as e:
        print(f"ETL ERROR: {repr(e)}")

        raise HTTPException(
            status_code=500,
            detail="Terjadi kesalahan saat menjalankan ETL. Periksa Runtime Logs.",
        )
