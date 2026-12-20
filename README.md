# NovaSMM V3

Mobil uyumlu Flask tabanlı SMM paneli. V2'nin koyu mor/lacivert arayüzü korunarak destek merkezi, gelişmiş admin yönetimi, USD bazlı sağlayıcı fiyatlandırması ve API durum kontrolü eklendi.

## Kurulum

```bash
pip install -r requirements.txt
cp .env.example .env
python app.py
```

`.env` içindeki `SECRET_KEY`, `ADMIN_PASSWORD` ve diğer ayarları kendinize göre değiştirin. `DATABASE_PATH` kalıcı disk üzerinde olmalıdır.

## Sağlayıcı entegrasyonu

Admin panelinden sağlayıcı HTTPS API URL'sini, USD/TRY kurunu ve kâr marjını girin. API anahtarını Render > Environment altında `PROVIDER_API_KEY` olarak saklayın. Kaynak koda eklemeyin.

Şu anki adapter standart SMM Panel API biçimini bekler: `action=services`, `action=add`, `action=status`. Sağlayıcınız farklı bir API şeması kullanıyorsa dokümana göre `Provider` sınıfı uyarlanmalıdır.

Servis sağlayıcı rate alanı USD / 1000 varsayılır. Satış fiyatı:

`TL / 1000 = USD rate × USD/TRY × (1 + kâr marjı / 100)`

Admin panelindeki katalog senkronizasyonu aynı sağlayıcı servis ID'sini günceller; manuel fiyat override edilen servislerin satış fiyatını korur.

## Destek sistemi

Kullanıcılar `/support` üzerinden talep açar ve aynı konuşmada yanıtları takip eder. Admin panelindeki Destek Gelen Kutusu üzerinden cevap verilebilir, talepler kapatılıp yeniden açılabilir.

## Güvenlik notu

Sohbette veya başka bir yerde paylaşılmış API anahtarlarını iptal edip yenileyin. `.env` dosyasını ve Render secrets değerlerini GitHub'a yüklemeyin. Gerçek kullanım için HTTPS, güçlü `SECRET_KEY`, güçlü admin parolası ve kalıcı veritabanı depolaması gereklidir.
