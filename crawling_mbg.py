import logging
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


# ============================================================
# 1. KONFIGURASI
# ============================================================

API_KEY = os.getenv("YOUTUBE_API_KEY") or os.getenv("API_KEY") or "AIzaSyA7gbMnY9--NagvS2sOuPsb0TeGt_f_pYI"
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql://neondb_owner:npg_9sXRndLDI8eb@ep-lucky-lab-azg5qce1-pooler.c-3.ap-southeast-1.aws.neon.tech/neondb?sslmode=require&channel_binding=require")

DB_CONFIG = {
    "host": "localhost",
    "database": "youtube_mbg",
    "user": "postgres",
    "password": "7805",
    "port": "5432",
}

WIB = ZoneInfo("Asia/Jakarta")
KEYWORD = "Makan Bergizi Gratis"
TANGGAL_MULAI_VIDEO = datetime(2026, 11, 6, 0, 0, tzinfo=WIB)
BATAS_AWAL_KOMENTAR = None
MAX_RUN_MINUTES = 10
MAX_RESULTS = 100
LOG_FILE = "etl_mbg.log"


# ============================================================
# 2. LOGGING
# ============================================================

handlers = [logging.StreamHandler()]
try:
    handlers.append(logging.FileHandler(LOG_FILE, encoding="utf-8"))
except OSError:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=handlers,
)
logger = logging.getLogger(__name__)


# ============================================================
# 3. FUNGSI WAKTU
# ============================================================

def waktu_sekarang():
    return datetime.now(WIB)


def waktu_ke_utc(dt):
    return dt.astimezone(timezone.utc).isoformat(
        timespec="seconds"
    ).replace("+00:00", "Z")


def parse_yt_ke_wib_aware(nilai):
    dt = datetime.fromisoformat(nilai.replace("Z", "+00:00"))
    return dt.astimezone(WIB)


def utc_ke_wib_naive(nilai):
    return parse_yt_ke_wib_aware(nilai).replace(tzinfo=None)


def waktu_database_sekarang():
    return waktu_sekarang().replace(tzinfo=None)


def masih_ada_waktu(batas_sesi):
    return waktu_sekarang() < batas_sesi


# ============================================================
# 4. KONEKSI YOUTUBE DAN POSTGRESQL
# ============================================================

def koneksi_youtube():
    api_key = os.getenv("YOUTUBE_API_KEY") or os.getenv("API_KEY") or API_KEY
    if not api_key or not api_key.strip():
        raise ValueError(
            "API_KEY masih kosong. Isi YOUTUBE_API_KEY atau API_KEY di Environment Variables terlebih dahulu."
        )

    return build(
        "youtube",
        "v3",
        developerKey=api_key.strip(),
        cache_discovery=False,
    )


def koneksi_database():
    database_url = os.getenv("DATABASE_URL") or DATABASE_URL
    if database_url and database_url.strip():
        return psycopg2.connect(database_url.strip())
    return psycopg2.connect(**DB_CONFIG)


# ============================================================
# 5. MENYIMPAN VIDEO KE TABEL video_youtube
# ============================================================

def simpan_video(cursor, connection, video_id, informasi):
    published_at = utc_ke_wib_naive(informasi["tanggal_upload"])

    cursor.execute(
        """
        INSERT INTO public.video_youtube
            (video_id, judul, published_at, status_crawling)
        VALUES (%s, %s, %s, 'pending')
        ON CONFLICT (video_id) DO UPDATE SET
            judul = EXCLUDED.judul,
            published_at = EXCLUDED.published_at
        """,
        (video_id, informasi["judul"], published_at),
    )
    connection.commit()


# ============================================================
# 6. PENCARIAN VIDEO BERDASARKAN WAKTU UPLOAD (created_at VIDEO)
# ============================================================

def cari_dan_simpan_video(youtube, cursor, connection, batas_sesi):
    jumlah_ditemukan = 0
    page_token = None
    published_after = waktu_ke_utc(TANGGAL_MULAI_VIDEO)
    published_before = waktu_ke_utc(waktu_sekarang())

    logger.info(
        f"Mencari video dengan kata kunci: '{KEYWORD}' (published_at >= {TANGGAL_MULAI_VIDEO.isoformat()})"
    )

    while masih_ada_waktu(batas_sesi):
        try:
            request = youtube.search().list(
                part="id,snippet",
                q=KEYWORD,
                type="video",
                order="date",
                publishedAfter=published_after,
                publishedBefore=published_before,
                maxResults=50,
                pageToken=page_token,
            )
            response = request.execute()

            for item in response.get("items", []):
                if not masih_ada_waktu(batas_sesi):
                    break

                video_id = item["id"].get("videoId")
                if not video_id:
                    continue

                informasi = {
                    "judul": item["snippet"].get("title", ""),
                    "tanggal_upload": item["snippet"]["publishedAt"],
                }

                simpan_video(cursor, connection, video_id, informasi)
                jumlah_ditemukan += 1

            page_token = response.get("nextPageToken")
            if not page_token:
                break

        except HttpError as e:
            logger.error(f"Gagal mencari video: {e}")
            break
        except Exception:
            connection.rollback()
            logger.exception("Kesalahan saat menyimpan hasil pencarian video.")
            break

    logger.info(f"Jumlah hasil video yang diproses dari pencarian: {jumlah_ditemukan}")
    return jumlah_ditemukan


# ============================================================
# 7. MENYIMPAN KOMENTAR UTAMA DAN BALASAN
# ============================================================

def simpan_komentar(cursor, connection, komentar_resource, video_id):
    snippet = komentar_resource.get("snippet", {})
    comment_id = komentar_resource.get("id")

    if not comment_id:
        return 0

    author_name = snippet.get("authorDisplayName", "Tidak diketahui")
    comment_text = snippet.get("textOriginal") or snippet.get("textDisplay", "")
    like_count = snippet.get("likeCount", 0)
    tanggal_asli = snippet.get("publishedAt")

    if not tanggal_asli:
        logger.warning(f"Komentar {comment_id} tidak memiliki publishedAt.")
        return 0

    comment_created_at_wib = parse_yt_ke_wib_aware(tanggal_asli)

    if BATAS_AWAL_KOMENTAR is not None and comment_created_at_wib < BATAS_AWAL_KOMENTAR:
        logger.debug(f"Komentar {comment_id} di luar batas waktu komentar, dilewati.")
        return 0

    comment_created_at_db = comment_created_at_wib.replace(tzinfo=None)
    crawled_at_db = waktu_database_sekarang()

    try:
        cursor.execute(
            """
            SELECT judul, published_at
            FROM public.video_youtube
            WHERE video_id = %s
            """,
            (video_id,),
        )
        video_row = cursor.fetchone()
        video_title = video_row[0] if video_row else None
        video_created_at = video_row[1] if video_row else None

        cursor.execute(
            """
            INSERT INTO public.komentar_youtube (
                comment_id,
                video_id,
                video_title,
                video_created_at,
                author_name,
                comment_text,
                comment_created_at,
                like_count,
                crawled_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (comment_id) DO UPDATE SET
                video_id = COALESCE(komentar_youtube.video_id, EXCLUDED.video_id),
                video_title = COALESCE(komentar_youtube.video_title, EXCLUDED.video_title),
                video_created_at = COALESCE(komentar_youtube.video_created_at, EXCLUDED.video_created_at),
                like_count = EXCLUDED.like_count,
                crawled_at = EXCLUDED.crawled_at
            RETURNING (xmax = 0) AS inserted
            """,
            (
                comment_id,
                video_id,
                video_title,
                video_created_at,
                author_name,
                comment_text,
                comment_created_at_db,
                like_count,
                crawled_at_db,
            ),
        )

        hasil = cursor.fetchone()
        connection.commit()

        if hasil and hasil[0]:
            logger.info(
                f"KOMENTAR BARU TERSIMPAN | {comment_id} | tgl_komentar={comment_created_at_db}"
            )
            return 1

        logger.debug(f"Komentar sudah ada, dilewati: {comment_id}")
        return 0

    except Exception as e:
        connection.rollback()
        logger.error(f"Gagal menyimpan komentar {comment_id}: {e}")
        return 0


# ============================================================
# 8. MENGAMBIL SELURUH BALASAN KOMENTAR
# ============================================================

def ambil_semua_balasan(
    youtube,
    cursor,
    connection,
    video_id,
    parent_comment_id,
    batas_sesi,
):
    jumlah_baru = 0
    page_token = None

    while masih_ada_waktu(batas_sesi):
        try:
            request = youtube.comments().list(
                part="snippet",
                parentId=parent_comment_id,
                maxResults=MAX_RESULTS,
                textFormat="plainText",
                pageToken=page_token,
            )
            response = request.execute()

            for balasan in response.get("items", []):
                if not masih_ada_waktu(batas_sesi):
                    break

                jumlah_baru += simpan_komentar(
                    cursor,
                    connection,
                    balasan,
                    video_id,
                )

            if not masih_ada_waktu(batas_sesi):
                break

            page_token = response.get("nextPageToken")
            if not page_token:
                break

        except HttpError as e:
            logger.warning(
                f"Gagal mengambil balasan untuk komentar {parent_comment_id}: {e}"
            )
            break
        except Exception:
            connection.rollback()
            logger.exception(
                f"Kesalahan saat mengambil balasan komentar {parent_comment_id}."
            )
            break

    return jumlah_baru


# ============================================================
# 9. MENGAMBIL KOMENTAR UTAMA DAN MENYIMPAN PROGRES VIDEO
# ============================================================

def ambil_komentar_video(
    youtube,
    cursor,
    connection,
    video_id,
    batas_sesi,
):
    jumlah_baru = 0

    cursor.execute(
        """
        SELECT next_page_token
        FROM public.video_youtube
        WHERE video_id = %s
        """,
        (video_id,),
    )
    row = cursor.fetchone()

    if not row:
        logger.warning(f"Video {video_id} belum ada di tabel video_youtube.")
        return 0

    page_token = row[0]

    while masih_ada_waktu(batas_sesi):
        try:
            request = youtube.commentThreads().list(
                part="snippet,replies",
                videoId=video_id,
                maxResults=MAX_RESULTS,
                order="time",
                textFormat="plainText",
                pageToken=page_token,
            )
            response = request.execute()

            items = response.get("items", [])

            if not items:
                cursor.execute(
                    """
                    UPDATE public.video_youtube
                    SET next_page_token = NULL,
                        status_crawling = 'completed',
                        last_checked_at = %s
                    WHERE video_id = %s
                    """,
                    (waktu_database_sekarang(), video_id),
                )
                connection.commit()
                page_token = None
                break

            halaman_selesai = True

            for item in items:
                if not masih_ada_waktu(batas_sesi):
                    halaman_selesai = False
                    break

                thread_snippet = item.get("snippet", {})
                top_level = thread_snippet.get("topLevelComment")

                if not top_level:
                    continue

                jumlah_baru += simpan_komentar(
                    cursor,
                    connection,
                    top_level,
                    video_id,
                )

                total_balasan = thread_snippet.get("totalReplyCount", 0)

                if total_balasan > 0 and masih_ada_waktu(batas_sesi):
                    jumlah_baru += ambil_semua_balasan(
                        youtube,
                        cursor,
                        connection,
                        video_id,
                        top_level["id"],
                        batas_sesi,
                    )

            if not halaman_selesai or not masih_ada_waktu(batas_sesi):
                return jumlah_baru

            page_token = response.get("nextPageToken")

            cursor.execute(
                """
                UPDATE public.video_youtube
                SET next_page_token = %s,
                    status_crawling = %s,
                    last_checked_at = %s
                WHERE video_id = %s
                """,
                (
                    page_token,
                    "in_progress" if page_token else "completed",
                    waktu_database_sekarang(),
                    video_id,
                ),
            )
            connection.commit()

            if not page_token:
                break

        except HttpError as e:
            pesan = str(e)

            if "commentsDisabled" in pesan:
                logger.warning(f"Komentar dinonaktifkan pada video {video_id}.")
                cursor.execute(
                    """
                    UPDATE public.video_youtube
                    SET status_crawling = 'completed',
                        next_page_token = NULL,
                        last_checked_at = %s
                    WHERE video_id = %s
                    """,
                    (waktu_database_sekarang(), video_id),
                )
                connection.commit()
                break

            if "pageToken" in pesan or "invalidPageToken" in pesan:
                logger.warning(
                    f"Page token tidak valid untuk video {video_id}. "
                    "Mengulang dari halaman pertama."
                )
                page_token = None
                cursor.execute(
                    """
                    UPDATE public.video_youtube
                    SET next_page_token = NULL,
                        status_crawling = 'pending'
                    WHERE video_id = %s
                    """,
                    (video_id,),
                )
                connection.commit()
                continue

            logger.error(f"Gagal mengambil komentar video {video_id}: {e}")
            break

        except Exception:
            connection.rollback()
            logger.exception(f"Kesalahan saat memproses video {video_id}.")
            break

    return jumlah_baru


# ============================================================
# 10. MENYIAPKAN VIDEO UNTUK EKSEKUSI SAAT DIPICU SCHEDULER
# ============================================================

def siapkan_video_sesi_baru(cursor, connection):
    cursor.execute(
        """
        UPDATE public.video_youtube
        SET status_crawling = 'pending',
            next_page_token = NULL
        WHERE status_crawling = 'completed'
        """
    )
    connection.commit()


# ============================================================
# 11. PROSES ETL
# ============================================================

def jalankan_etl():
    mulai_eksekusi = waktu_sekarang()
    batas_sesi = mulai_eksekusi + timedelta(minutes=MAX_RUN_MINUTES)

    logger.info("=" * 65)
    logger.info("MULAI PROSES ETL KOMENTAR YOUTUBE MBG")
    logger.info(f"Kata kunci: {KEYWORD}")
    logger.info(f"Batas awal created_at video: {TANGGAL_MULAI_VIDEO.strftime('%d-%m-%Y %H:%M WIB')}")
    logger.info(f"Waktu eksekusi saat ini: {mulai_eksekusi.strftime('%d-%m-%Y %H:%M:%S WIB')}")
    logger.info("=" * 65)

    youtube = koneksi_youtube()
    connection = None
    cursor = None

    try:
        connection = koneksi_database()
        cursor = connection.cursor()

        siapkan_video_sesi_baru(cursor, connection)

        total_video_ditemukan = cari_dan_simpan_video(
            youtube,
            cursor,
            connection,
            batas_sesi,
        )

        total_video_diperiksa = 0
        total_komentar_baru = 0

        if masih_ada_waktu(batas_sesi):
            cursor.execute(
                """
                SELECT video_id, judul
                FROM public.video_youtube
                WHERE status_crawling IS DISTINCT FROM 'completed'
                ORDER BY published_at DESC NULLS LAST
                """
            )
            daftar_video = cursor.fetchall()

            if not daftar_video:
                logger.info("Tidak ada video baru atau berstatus pending untuk diperiksa.")
            else:
                for video_id, judul in daftar_video:
                    if not masih_ada_waktu(batas_sesi):
                        logger.info("Batas waktu satu putaran eksekusi tercapai, progres disimpan.")
                        break

                    logger.info(f"Memeriksa video: {judul} | {video_id}")
                    total_video_diperiksa += 1

                    total_komentar_baru += ambil_komentar_video(
                        youtube,
                        cursor,
                        connection,
                        video_id,
                        batas_sesi,
                    )

        ringkasan = {
            "total_video_ditemukan": total_video_ditemukan,
            "total_video_diperiksa": total_video_diperiksa,
            "total_komentar_baru": total_komentar_baru,
        }

        logger.info("=" * 65)
        logger.info("PROSES ETL SELESAI")
        logger.info(f"Total hasil video pencarian: {total_video_ditemukan}")
        logger.info(f"Total video diperiksa: {total_video_diperiksa}")
        logger.info(f"Total komentar baru tersimpan: {total_komentar_baru}")
        logger.info("=" * 65)

        return ringkasan

    finally:
        if cursor is not None:
            cursor.close()

        if connection is not None:
            connection.close()

        logger.info("Koneksi PostgreSQL ditutup.")


# ============================================================
# 12. PROGRAM UTAMA
# ============================================================

if __name__ == "__main__":
    try:
        jalankan_etl()
    except Exception:
        logger.exception("ETL mengalami kesalahan.")