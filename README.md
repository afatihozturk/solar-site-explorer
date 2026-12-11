# Solar Site Explorer

Türkiye'de bir güneş enerjisi santrali (GES) sahası için teknik ön değerlendirme aracı. Haritada bir nokta seçilir ya da saha poligonu çizilir; uygulama araziyi 3D gösterir, Copernicus DEM'den rakım, eğim ve bakıyı, uydu verisinden son 12 ayın güneş ışınımını, çevredeki dağların ufkunu ve 1 kWp için tahmini üretimi hesaplar.

GridLens bitirme projesinin (CS491) saha analizi bileşenidir.

> Bu araç yalnızca teknik ön değerlendirme sağlar. Kadastro, mülkiyet, imar, çevresel izinler ve şebeke bağlantısı ayrıca doğrulanmalıdır.

## Özellikler

- **Konum:** koordinat (`36.95, 38.95`, `39,92 32,85`) ya da adres yazılır veya haritaya tıklanır; yazarken öneri çıkar. Yurt dışı ve deniz noktaları ayrı mesajla reddedilir, ters yazılmış enlem/boylam için yer değiştirme önerilir.
- **Arazi:** nokta ve 100 m çevresi için rakım, eğim ve bakı (Copernicus DEM GLO-30, yoksa GLO-90).
- **Ufuk:** 40 km'ye kadar 360° arazi ufku, güneşin yıl içinde arazinin arkasında kaldığı süre, 21 Aralık ve 21 Haziran güneş yolları, PVGIS ufkuyla karşılaştırma.
- **Üretim:** pvlib ile 1 kWp başına yıllık ve aylık üretim (kWh/kWp); güneye bakan sabit sehpa ve araziye paralel montaj, ufuk kaybı, saatlik CSV.
- **Güneş:** yıllık ve günlük yatay ışınım, aylık grafik, veri kaynağı ve eksiksizlik, saatlik CSV (standart ve Excel biçimi).
- **Saha ve proje:** poligon çizme, düzenleme, yapıştırma; alan (m², dönüm), Türkiye kontrolü, SQLite'ta proje/saha kaydı.
- **Uygunluk puanı:** eğim, bakı ve enerjiden 0-100 puan, ayrı güven düzeyi ve bileşenler.
- **Harita:** uydu ya da sokak haritası, 2D/3D, "etrafında dön" turu.

## Mimari

- **Backend:** Python 3.12, FastAPI. Dış servis çağrıları ortak bir HTTP istemcisinden geçer (zaman aşımı, yeniden deneme, gizli değer maskeleme) ve diskte süreli önbelleğe yazılır.
- **Frontend:** derleme adımı olmayan saf ES modülleri; MapLibre GL JS (3D arazi), Chart.js, Terra Draw (poligon). Kütüphaneler jsDelivr'den sabit sürümle yüklenir.
- **Hesap:** ufuk DEM üzerinden ışın taramasıyla, üretim pvlib (Huld DC modeli, PVGIS crystSi katsayıları) ile, alan saha merkezli eşit uzaklıklı (AEQD) projeksiyonda hesaplanır.

## Gereksinimler

- Python **3.12** (`numpy` 2.5.4 ve `rasterio` 1.5.2 en az 3.12 istiyor)
- macOS'ta Apple silikonda 14, Intel'de 15 ya da üstü (`pyproj` 3.8.0 hazır paketleri); daha eskisinde conda-forge
- WebGL2 destekleyen güncel bir tarayıcı
- İnternet bağlantısı (DEM, ışınım, adres ve harita karoları dış servislerden gelir)

## Kurulum

```bash
git clone https://github.com/afatihozturk/solar-site-explorer.git
cd solar-site-explorer
python3.12 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env               # Windows: copy .env.example .env
```

Windows'ta `pip install rasterio` GDAL hatası verirse conda-forge kullanın:

```bash
conda create -n solar -c conda-forge python=3.12 rasterio=1.5.2
conda activate solar
pip install -r requirements.txt
```

### `.env` ayarları

| Değişken | Gerekli mi | Açıklama |
|---|---|---|
| `CONTACT_EMAIL` | Evet | Nominatim kullanım politikası tanıtıcı bir User-Agent istiyor; e-posta yalnızca orada kullanılır. Boşsa adres araması ve konum adı kapalı kalır. |
| `NOMINATIM_BASE_URL` | Hayır | Varsayılan genel sunucu. Boş bırakılırsa Nominatim çağrıları kapanır. |
| `PHOTON_BASE_URL` | Hayır | Yazarken öneriler (Photon, komoot). Boşsa öneriler kapanır. |
| `ESRI_API_KEY` | Hayır | ArcGIS Location Platform anahtarı. Varsa uydu altlığı Esri World Imagery olur, yoksa EOX. Anahtar yalnız sunucuda kalır. |

## Çalıştırma

```bash
uvicorn backend.main:app --reload
```

Tarayıcıda: http://localhost:8000

## Testler

```bash
pytest                 # çevrimdışı testler, dış servise istek atmaz
pytest -m network      # gerçek servislerle kabul testleri (internet gerekir)
python scripts/check_sources.py   # her dış kaynağa tek istek: durum, süre, yanıt biçimi
```

Çevrimdışı testlerin bir kısmı `.env` içinde `CONTACT_EMAIL` dolu olduğunu, bir kısmı da klasörün bir git deposu olduğunu varsayar.

## API

Hata yanıtı her uçta aynıdır: `{"error_code": "...", "message": "..."}`.

| Uç nokta | Döndürür |
|---|---|
| `GET /api/geocode?q=` | En fazla 5 konum adayı |
| `GET /api/suggest?q=` | Yazarken öneriler |
| `GET /api/location?lat=&lon=` | `ok`, `outside_turkey` ya da `sea`; il, ilçe, görünen ad |
| `GET /api/terrain?lat=&lon=` | Rakım, eğim, bakı (nokta ve 100 m çevre ortalaması) |
| `GET /api/horizon?lat=&lon=` | 360° ufuk profili, güneşin arazi arkasında kaldığı pay, güneş yolları, PVGIS karşılaştırması |
| `GET /api/pv?lat=&lon=` | İki montaj için yıllık ve aylık kWh/kWp, ufuk kaybı |
| `GET /api/pv.csv?lat=&lon=[&format=excel]` | Saatlik üretim |
| `GET /api/solar?lat=&lon=` | Yıllık ve aylık ışınım, kaynak, eksiksizlik |
| `GET /api/solar.csv?lat=&lon=[&format=excel]` | Saatlik ışınım |
| `GET /api/imagery?lat=&lon=` | Uydu görüntüsünün tarihi |
| `POST/GET/PATCH/DELETE /api/projects...` | Proje kayıtları |
| `POST/GET/PATCH/DELETE /api/sites...` | Saha poligonları (alan, çevre, merkez, Türkiye kontrolü) |
| `POST /api/geometry/validate` | Kaydetmeden poligon doğrulama |
| `POST /api/suitability` | Nokta ya da poligon için 0-100 uygunluk puanı |
| `GET /api/sites/{id}/terrain` | Kayıtlı sahanın arazi istatistikleri |

## Proje yapısı

```
backend/
  main.py           FastAPI uygulaması, /api/* uçları ve ön yüz dosyaları
  config.py         ayarlar, eşikler, sabit sürümler
  http_client.py    ortak HTTP istemcisi
  geocode.py        koordinat ayrıştırma, Nominatim
  suggest.py        Photon önerileri
  boundaries.py     Türkiye ve deniz kontrolü
  terrain.py        Copernicus DEM, eğim, bakı
  horizon.py        arazi ufku ve güneş gölgesi
  pv.py             pvlib ile üretim tahmini
  pvgis.py          PVGIS ufku ve doğrulama çağrıları
  validation.py     PVGIS ile karşılaştırma
  solar.py          Open-Meteo uydu ışınımı ve ERA5
  geometry.py       saha poligonu doğrulama ve alan
  suitability.py    uygunluk puanı
  store.py, projects.py, migrations/   SQLite kalıcılık ve proje uçları
  imagery.py, basemap.py, cache.py     görüntü tarihi, altlık seçimi, disk önbelleği
frontend/           index.html, style.css ve ES modülleri (map, search, draw, sites, cards/)
data/boundaries/    Türkiye poligonu, kara poligonu, DEM karo listesi
scripts/            ölçüm, doğrulama ve duman testi betikleri
tests/              pytest testleri ve sabit örnek yanıtlar
```

## Veri kaynakları ve lisanslar

| Kaynak | Kullanım | Lisans |
|---|---|---|
| Copernicus DEM GLO-30 / GLO-90 (AWS) | Rakım, eğim, bakı, ufuk | Ücretsiz ve açık; "produced using Copernicus WorldDEM-30 © DLR e.V. 2010-2014 and © Airbus Defence and Space GmbH 2014-2018" |
| Open-Meteo Satellite Radiation (EUMETSAT LSA SAF) ve ERA5 | Saatlik ışınım ve sıcaklık | CC BY 4.0 |
| Nominatim ve Photon (OpenStreetMap) | Adres araması, öneri | ODbL; kullanım politikalarına uyulur |
| OpenStreetMap karoları | Sokak haritası | ODbL |
| Esri World Imagery | Uydu altlığı (anahtarla) | ArcGIS Location Platform koşulları |
| EOxCloudless 2025 (Sentinel-2) | Uydu altlığı (anahtarsız) | CC BY-NC-SA 4.0, ticari olmayan kullanım |
| Mapzen/Tilezen Terrarium | 3D arazi | Mapzen atıf koşulları |
| Natural Earth 1:10m | Türkiye ve kara sınırı | Kamu malı |
| PVGIS 5.3 (JRC) | Ufuk ve üretim karşılaştırması | Kaynak belirtilerek |
| pvlib | Güneş konumu, üretim modeli | BSD-3-Clause |

Atıfların tamamı arayüzde "Veri kaynakları" bölümünde görünür.

## Bilinen sınırlamalar

- Türkiye ve deniz kontrolü 1:10m Natural Earth sınırıyla yapılır; kıyıya çok yakın noktalar yanlış sınıflanabilir.
- Copernicus DEM bir yüzey modelidir; bina ve ağaç yükseklikleri rakım ve eğime dahildir.
- Son 12 ayın ışınımı uzun dönem normali değildir; üretim 1 kWp başınadır, sıralar arası gölge hesaba katılmaz.
- Ufuk yalnızca arazi ufkudur; yakındaki bina ve ağaç gölgesi kapsam dışıdır.
- Nominatim, Photon ve Open-Meteo ücretsiz kamu servisleridir; yoğun ya da toplu kullanım için uygun değildir.
