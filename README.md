## Struktur Folder

```text
.
├── .env.example              # Template konfigurasi environment
├── requirements.txt          # Daftar dependensi Python
├── integration-failed.py     # File 1: monitor integrasi status ERROR & kirim alert (Telegram / WA)
├── device-offline.py         # File 2: monitor status PDU RACK 1 dan RACK 2 & kirim rekap status (Telegram / WA)
```

---

## Persyaratan Sistem & Instalasi

### Lingkungan Python
Pastikan **Python 3.10** atau versi di atasnya telah terinstal. Instal modul yang dibutuhkan dengan salah satu cara berikut:

**Instalasi langsung via `pip`:**
```bash
python -m pip install --upgrade pip
pip install requests python-dotenv
```

**Atau menggunakan `requirements.txt`:**
```bash
pip install -r requirements.txt
```

---

### Menjalankan Per File
```bash
python -u only-device-offline.py
```
