import logging
import time
from datetime import datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo

import psycopg2
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError


# ============================================================
# 1. KONFIGURASI
# ============================================================

API_KEY = "AIzaSyA7gbMnY9--NagvS2sOuPsb0TeGt_f_pYI"

DB_CONFIG = {
    "host": "localhost",
    "database": "youtube_mbg",
    "user": "postgres",
    "password": "7805", 
    "port": "5432",
}

WIB = ZoneInfo("Asia/Jakarta")

# Satu kata kunci sesuai kesepakatan.
KEYWORD = "Makan Bergizi Gratis"

# Video yang diunggah mulai 6 November 2026 sampai waktu pencarian.
TANGGAL_MULAI_VIDEO = datetime(2026, 11, 6, 0, 0, tzinfo=WIB)

JAM_MULAI = dt_time(22, 0)
JAM_SELESAI = dt_time(23, 0)

# Jeda antar putaran pemeriksaan dan frekuensi pencarian video.
POLL_INTERVAL_MINUTES = 5
SEARCH_REFRESH_MINUTES = 15

MAX_RESULTS = 100
LOG_FILE = "etl_mbg.log"


# ============================================================
# 2. LOGGING
# ============================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[
        logging.FileHandler(LOG_FILE, encoding="utf-8"),
        logging.StreamHandler(),
    ],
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


def utc_ke_wib_naive(nilai):
    """Mengubah waktu ISO dari YouTube (UTC) menjadi WIB tanpa timezone."""
    dt = datetime.fromisoformat(nilai.replace("Z", "+00:00"))
    return dt.astimezone(WIB).replace(tzinfo=None)


def waktu_database_sekarang():
    """Waktu crawling dalam WIB, disimpan sebagai timestamp tanpa timezone."""
    return waktu_sekarang().replace(tzinfo=None)


def masih_ada_waktu(batas_sesi):
    return waktu_sekarang() < batas_sesi


# ============================================================
# 4. KONEKSI YOUTUBE DAN POSTGRESQL
# ============================================================

def koneksi_youtube():
    if not API_KEY.strip():
        raise ValueError("API_KEY masih kosong. Isi API Key YouTube terlebih dahulu.")

    return build(
        "youtube",
        "v3",
        developerKey=API_KEY,
        cache_discovery=False,
    )


def koneksi_database():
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
# 6. PENCARIAN VIDEO SEJAK 6 NOVEMBER 2026
# ============================================================

def cari_dan_simpan_video(youtube, cursor, connection, batas_sesi):
    """
    Mengambil seluruh halaman hasil pencarian selama waktu sesi masih tersedia.
    Video yang sudah ada tidak dibuat ulang karena video_id adalah Primary Key.
    """
    jumlah_ditemukan = 0
    page_token = None
    published_after = waktu_ke_utc(TANGGAL_MULAI_VIDEO)
    published_before = waktu_ke_utc(waktu_sekarang())

    logger.info(f"Mencari video dengan kata kunci: {KEYWORD}")

    while masih_ada_waktu(batas_sesi):
        try:
            request = youtube.search().list(
                part="id,snippet",
                q=KEYWORD,
                type="video",
                order="date",
                publishedAfter=published_after,
                publishedBefore=published_before,
                maxResults=50,  # Batas maksimum search.list adalah 50.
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
    """
    Menerima resource komentar utama maupun balasan.
    Keduanya disimpan ke tabel yang sama tanpa kolom jenis/parent_id.
    """
    snippet = komentar_resource.get("snippet", {})
    comment_id = komentar_resource.get("id")

    if not comment_id:
        return 0

    author = snippet.get("authorDisplayName", "Tidak diketahui")
    teks = snippet.get("textOriginal") or snippet.get("textDisplay", "")
    tanggal_asli = snippet.get("publishedAt")

    if not tanggal_asli:
        logger.warning(f"Komentar {comment_id} tidak memiliki publishedAt.")
        return 0

    tanggal_database = utc_ke_wib_naive(tanggal_asli)
    waktu_crawling = waktu_database_sekarang()

    try:
        cursor.execute(
            """
            INSERT INTO public.komentar_youtube
                (comment_id, author, komentar, tanggal, video_id, waktu_crawling)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (comment_id) DO UPDATE SET
                video_id = COALESCE(
                    komentar_youtube.video_id,
                    EXCLUDED.video_id
                ),
                waktu_crawling = COALESCE(
                    komentar_youtube.waktu_crawling,
                    EXCLUDED.waktu_crawling
                )
            RETURNING (xmax = 0) AS inserted
            """,
            (
                comment_id,
                author,
                teks,
                tanggal_database,
                video_id,
                waktu_crawling,
            ),
        )

        hasil = cursor.fetchone()
        connection.commit()

        if hasil and hasil[0]:
            logger.info(f"KOMENTAR BARU TERSIMPAN | {comment_id}")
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
    """
    comments.list mengambil balasan per komentar utama.
    Pagination balasan dijalankan sampai habis atau waktu sesi berakhir.
    Jika sesi terhenti di tengah, balasan akan diperiksa ulang pada sesi berikutnya;
    duplikasi dicegah oleh Primary Key comment_id.
    """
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
    """
    Memproses satu halaman komentar utama beserta seluruh balasannya.
    next_page_token disimpan setelah satu halaman selesai diproses.
    Jika program berhenti di tengah halaman, halaman tersebut diulang
    pada sesi berikutnya dan duplikasi dicegah oleh comment_id.
    """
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

                # Ambil seluruh balasan, bukan hanya cuplikan replies
                # yang mungkin disertakan oleh commentThreads.list.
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
                # Jangan majukan token jika halaman belum selesai.
                # Halaman ini akan diulang pada jadwal berikutnya.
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
# 10. MENGATUR STATUS VIDEO UNTUK SESI BARU
# ============================================================

def siapkan_video_sesi_baru(cursor, connection):
    """
    Video yang sudah selesai pada hari sebelumnya diperiksa ulang dari awal
    untuk menemukan komentar/balasan terbaru. Video yang belum selesai tetap
    melanjutkan next_page_token terakhir.
    """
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
# 11. PROSES ETL PUKUL 22.00-23.00 WIB
# ============================================================

def jalankan_etl():
    sekarang = waktu_sekarang()

    awal_sesi = datetime.combine(
        sekarang.date(),
        JAM_MULAI,
        tzinfo=WIB,
    )
    akhir_sesi = datetime.combine(
        sekarang.date(),
        JAM_SELESAI,
        tzinfo=WIB,
    )

    # Jika dijalankan sebelum pukul 22.00, tunggu sampai jadwal mulai.
    if sekarang < awal_sesi:
        logger.info("Menunggu sampai pukul 22.00 WIB...")
        while waktu_sekarang() < awal_sesi:
            time.sleep(1)

    if waktu_sekarang() >= akhir_sesi:
        logger.warning("Waktu sesi 22.00-23.00 WIB sudah berakhir. ETL tidak dijalankan.")
        return

    logger.info("=" * 65)
    logger.info("MULAI PROSES ETL KOMENTAR YOUTUBE MBG")
    logger.info(f"Kata kunci: {KEYWORD}")
    logger.info(f"Video sejak: {TANGGAL_MULAI_VIDEO.strftime('%d-%m-%Y %H:%M WIB')}")
    logger.info("Waktu crawling: 22.00-23.00 WIB")
    logger.info("=" * 65)

    youtube = koneksi_youtube()
    connection = None
    cursor = None

    try:
        connection = koneksi_database()
        cursor = connection.cursor()

        siapkan_video_sesi_baru(cursor, connection)

        total_video_ditemukan = 0
        total_video_diperiksa = 0
        total_komentar_baru = 0

        waktu_pencarian_berikutnya = waktu_sekarang()

        while masih_ada_waktu(akhir_sesi):
            siklus_mulai = time.monotonic()

            # Cari video baru saat awal sesi dan setiap 15 menit.
            if waktu_sekarang() >= waktu_pencarian_berikutnya:
                total_video_ditemukan += cari_dan_simpan_video(
                    youtube,
                    cursor,
                    connection,
                    akhir_sesi,
                )
                waktu_pencarian_berikutnya = (
                    waktu_sekarang()
                    + timedelta(minutes=SEARCH_REFRESH_MINUTES)
                )

            if not masih_ada_waktu(akhir_sesi):
                break

            # Ambil video yang masih pending atau belum selesai.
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
                logger.info(
                    "Belum ada video yang perlu diproses. "
                    "Menunggu jadwal pemeriksaan berikutnya."
                )
            else:
                for video_id, judul in daftar_video:
                    if not masih_ada_waktu(akhir_sesi):
                        break

                    logger.info(f"Memeriksa video: {judul} | {video_id}")
                    total_video_diperiksa += 1

                    total_komentar_baru += ambil_komentar_video(
                        youtube,
                        cursor,
                        connection,
                        video_id,
                        akhir_sesi,
                    )

            logger.info(
                f"Ringkasan sementara: video diperiksa={total_video_diperiksa}, "
                f"komentar baru={total_komentar_baru}"
            )

            if not masih_ada_waktu(akhir_sesi):
                break

            durasi_siklus = time.monotonic() - siklus_mulai
            waktu_tunggu = max(
                0,
                POLL_INTERVAL_MINUTES * 60 - durasi_siklus,
            )
            sisa_waktu = (akhir_sesi - waktu_sekarang()).total_seconds()
            time.sleep(min(waktu_tunggu, max(0, sisa_waktu)))

        logger.info("=" * 65)
        logger.info("PROSES ETL SELESAI")
        logger.info(f"Total hasil video pencarian: {total_video_ditemukan}")
        logger.info(f"Total video diperiksa: {total_video_diperiksa}")
        logger.info(f"Total komentar baru tersimpan: {total_komentar_baru}")
        logger.info("Batas akhir sesi: 23.00 WIB")
        logger.info("=" * 65)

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
