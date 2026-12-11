# Radar Konten — Bagian 1

Sistem ini jalan otomatis di GitHub (laptop boleh mati). 3x sehari (sekitar 07:00, 12:00, dan 19:00 WIB) dia ngecek 6 media radar, nyaring artikelnya pakai Claude, terus ngirim **satu email rangkuman** kalau ada ide konten yang lolos.

## Alurnya

1. **Ambil artikel**: Hypebeast, Highsnobiety, Dazed, dan Field Mag lewat RSS. SSENSE dan Dover Street Market dibaca langsung dari halaman webnya.
2. **Cek catatan**: artikel yang pernah diproses dilewati (lihat "Catatan anti-dobel" di bawah).
3. **Saringan 1, kata buang**: judul yang mengandung kata di `kata_buang` (sale, restock, giveaway, dll) langsung dibuang. Gratis, nggak pakai Claude.
4. **Saringan 2, Claude Haiku**: Haiku menilai tiap artikel pakai aturan di `prompts/kriteria.md`.
5. **Ide angle, Claude Sonnet**: buat artikel yang lolos, Sonnet bikin 1–2 angle (judul angle, hook, alur) sesuai gaya di `prompts/gaya_channel.md`.
6. **Email**: isinya judul, link, alasan lolos, angle, catatan cek fakta, plus link gambar/video dari artikelnya.

## Catatan anti-dobel

Semua artikel yang pernah diproses dicatat di **`data/seen.json`** di repo ini. File itu otomatis di-update dan di-commit tiap kali sistem jalan. Status yang dipakai:

| Status | Artinya |
|---|---|
| `terkirim` | lolos dan udah masuk email |
| `ditolak` | dinilai Claude, nggak lolos (alasannya ikut dicatat) |
| `dibuang-keyword` | kena kata buang |
| `duplikat` | judulnya mirip banget sama yang udah dikirim (misal berita sama di 2 media) |
| `awal-dilewati` | artikel lama waktu sumber baru pertama kali ditambahkan |

Catatan yang umurnya lebih dari 120 hari dihapus otomatis biar file-nya nggak bengkak.

## Mengubah pengaturan (tanpa ngoding)

Buka file-nya di GitHub, klik ikon pensil, edit, terus klik **Commit changes**.

- `prompts/kriteria.md`: aturan artikel yang lolos atau dibuang
- `prompts/gaya_channel.md`: gaya tulisan angle dan hook
- `config.yaml`: sumber, kata buang, topik prioritas, email tujuan, model Claude

## Perintah manual

Masuk tab **Actions** → **Radar Konten** → **Run workflow** → pilih mode:

- `tes-email`: cuma kirim email tes buat ngecek pengaturan Gmail
- `normal`: jalanin radar sekarang, nggak usah nunggu jadwal

## Kalau ada masalah

- Kalau satu sumber gagal 6 kali berturut-turut (±2 hari), lo dapat email peringatan sekali. Sumber lain tetap jalan.
- Kalau Claude gagal 2 kali berturut-turut (API key salah atau saldo habis), lo juga dapat email peringatan.
- Detail error tiap jalan bisa dilihat di tab **Actions** → klik salah satu jalan → **Jalankan radar**.
