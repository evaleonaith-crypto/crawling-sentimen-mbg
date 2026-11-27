import os
from fastapi import FastAPI, Header, HTTPException
import uvicorn
from crawling_mbg import jalankan_etl

app = FastAPI(title="API Crawling MBG")

SECRET_API_KEY = os.getenv("SECRET_API_KEY", "eppoyy")


@app.get("/")
def home():
    return {
        "status": "online",
        "message": "API Crawling MBG siap digunakan",
    }


@app.post("/run-crawling")
def trigger_etl(x_api_key: str | None = Header(default=None, alias="X-API-Key")):
    if not SECRET_API_KEY or x_api_key != SECRET_API_KEY:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Invalid API Key",
        )

    try:
        ringkasan = jalankan_etl()
        return {
            "status": "success",
            "message": "Pipeline crawling MBG berhasil dieksekusi!",
            "data": ringkasan,
        }
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=str(e),
        )


if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)