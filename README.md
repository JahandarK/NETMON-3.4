# NetMon v3.4.0

Şəbəkədəki cihazları (Access Point, switch, kamera, barmaq izi, printer və s.) ping ilə izləyən Windows proqramı. Cihaz cavab verməyəndə ekranda xəbərdarlıq göstərir və telefona bildiriş göndərir.

**Müəllif:** Jahandar Talibov

## Mündəricat

1. [Proqram nə edir](#proqram-nə-edir)
2. [Quraşdırma](#quraşdırma)
3. [İlk ayarlar](#ilk-ayarlar)
4. [Telefon bildirişləri (ntfy)](#telefon-bildirişləri-ntfy)
5. [Ekranlar](#ekranlar)
6. [Statuslar nə deməkdir](#statuslar-nə-deməkdir)
7. [Yoxlama necə işləyir](#yoxlama-necə-işləyir)
8. [Texniki iş rejimi](#texniki-iş-rejimi)
9. [Devices.csv](#devicescsv)
10. [Proqramın yaratdığı fayllar](#proqramın-yaratdığı-fayllar)
11. [Kod faylları](#kod-faylları)
12. [Problemlər və həlli](#problemlər-və-həlli)

## Proqram nə edir

- Hər kateqoriyanı öz intervalı ilə avtomatik yoxlayır, məsələn, Access Point hər dəqiqə, kameralar 15 dəqiqədən bir.
- Cihaz sönəndə və qayıdanda ekranda və telefonda xəbər verir.
- Paket itirən ("qeyri-stabil") və pingi yüksək olan cihazları tapır.
- Tarixçəni saxlayır və 24 saat, 7 gün, 30 gün üçün hesabat göstərir.
- Hər gün "NetMon işləyir" hesabatı göndərir. Səhər bu mesaj gəlmirsə, proqram və ya kompüter işləmir.
- Bu kompüterin öz şəbəkəsi kəsiləndə monitorinqi dayandırır və bütün cihazları səhvən "sönülü" yazmır.

## Quraşdırma

### Exe ilə

1. `NetworkChecker.exe` faylını ayrıca qovluğa qoyun, məsələn, `C:\NetMon`. `Program Files` uyğun deyil, çünki proqram öz fayllarını exe-nin yanında yaradır.
2. Exe-ni açın. Windows "Windows protected your PC" göstərsə, **More info → Run anyway** seçin. Bu, exe-nin rəqəmsal sertifikatı olmadığı üçün çıxır.

### Python ilə

Python 3.12 və ya daha yeni versiya lazımdır.

```bash
pip install -r requirements.txt
python main.py
```

### Exe-ni yığmaq

Windows-da, layihə qovluğunda:

```bash
pip install -r requirements.txt
pyinstaller --clean NetworkChecker.spec
```

Hazır fayl: `dist\NetworkChecker.exe`.

## İlk ayarlar

Proqram ilk dəfə boş açılır və aşağıda "CSV file not found" yazısı görünə bilər. Bu normaldır.

1. **Cihazları əlavə edin:** "+ Cihaz əlavə et". Bir IP (`192.168.1.10`) və ya aralıq (`192.168.1.1-50`) yaza bilərsiniz. Çox cihaz varsa, `Devices.example.csv` faylını `Devices.csv` adı ilə kopyalayıb doldurun.
2. **Avtomatik yoxlamanı qurun:** "Auto Refresh" ekranında hər kateqoriya üçün qayda əlavə edin. **Qayda yoxdursa, proqram cihazları özü yoxlamır.**
3. **Telefonu qoşun:** növbəti bölməyə baxın.

## Telefon bildirişləri (ntfy)

Bildirişlər pulsuz [ntfy](https://ntfy.sh) xidməti ilə göndərilir, hesab açmaq lazım deyil.

1. Telefona **ntfy** proqramını yükləyin.
2. NetMon-da **Settings → Telefon bildirişləri (ntfy)** bölməsini açın və **Təsadüfi ad yarat** düyməsinə basın.
3. Telefondakı ntfy proqramında "+" basıb eyni topic adına abunə olun.
4. NetMon-da **Test bildirişi göndər** ilə yoxlayın, sonra **Yadda saxla** basın. Proqramı yenidən açmaq lazım deyil.

> **Vacib:** topic parol kimidir. Adını bilən hər kəs bildirişləri oxuya və telefondan əmr göndərə bilər. Çətin ad seçin və onu heç yerdə paylaşmayın. Ayrı-ayrı yerlərdə işləyən hər NetMon üçün ayrı topic istifadə edin.

### Hansı bildirişlər gəlir

| Bildiriş | Nə vaxt |
|---|---|
| Cihaz OFFLINE oldu | Kəsilmə təsdiqlənəndə |
| Kütləvi kəsilmə | 20 və ya daha çox cihaz birlikdə sönəndə (bir mesajda) |
| Yenidən online | Xəbər verilmiş cihaz qayıdanda, nə qədər sönülü qaldığı ilə |
| Gündəlik hesabat | Hər gün saat 09:00-da, qeyri-stabil cihazların siyahısı ilə |
| Gecə xülasəsi | Gecə rejimi bitəndə |

**Gecə rejimi** (standart 00:00–07:00): telefona dərhal yalnız seçilmiş kateqoriyaların (standart: Access Point, Switch) bildirişi gəlir. Qalanları səhər bir mesajda toplanır.

## Ekranlar

| Ekran | Nə göstərir |
|---|---|
| **Dashboard** | Ümumi vəziyyət, problemli cihazlar, son 24 saatın kəsilmələri |
| **Bütün cihazlar** | Əsas cədvəl: axtarış, filtr, seçim, CSV export |
| **Qeyri-stabil** | Yalnız paket itirən və tez-tez kəsilən cihazlar |
| **Hadisələr / Logs** | Status dəyişikliklərinin tarixçəsi |
| **Hesabatlar** | 24 saat / 7 gün / 30 gün üzrə uğurlu yoxlama faizi, ping, itki |
| **Rezerv / Boş IP** | Gələcək üçün saxlanılan və boş IP-lər; bunlara avtomatik ping atılmır |
| **Auto Refresh** | Kateqoriyalar üzrə avtomatik yoxlama qaydaları |
| **Settings** | ntfy, gecə rejimi, hədlər və vaxtlar |

Cədvəldə iki dəfə klik cihazın detallarını açır. Sağ klik menyusunda `ping -t`, traceroute, redaktə, deaktiv etmək və silmək var. Sütun başlığının kənarını çəkərək eni dəyişmək olar, bu en yadda qalır. Başlığa sağ klik sütunu gizlədir.

**"Stabillik"** sütunu son 30 yoxlamadır: yaşıl uğurlu, qırmızı cavabsız, sarı yavaş və ya qismən itkili, boz məlumat yoxdur.

## Statuslar nə deməkdir

| Status | Mənası |
|---|---|
| **Online** | Cavab verir, problem yoxdur |
| **Offline (təsdiq gözlənilir)** | Son yoxlamada cavab vermədi, hələ təsdiqlənməyib |
| **Offline** | Kəsilmə təsdiqlənib |
| **Qeyri-stabil** | Cavab verir, amma paket itirir və ya tez-tez kəsilir |
| **Yoxlanılmayıb** | Hələ yoxlanmayıb və ya son nəticə köhnəlib |
| **Deaktiv** | Müvəqqəti söndürülüb: ping atılmır, bildiriş gəlmir |

"Yüksək ping" ayrıca status deyil, xəbərdarlıqdır.

## Yoxlama necə işləyir

1. Cihaza 1 ping göndərilir. Cavab gəlsə, Online sayılır.
2. Cavab yoxdursa, daha 3 ping göndərilir.
3. Yenə cavab yoxdursa, cihaz 10 saniyə hər saniyə yoxlanılır. Bu müddətdə cavab versə, qısa kəsilmə kimi yazılır və bildiriş getmir.
4. Bu müddətdə də cavab verməsə, kəsilmə təsdiqlənir və bildiriş göndərilir.

**İtki testi:** şübhəli cihaza əvvəl 10 ping göndərilir. Onların bir hissəsi itsə, test 100 pingə qədər davam edir. 5 və ya daha çox itki "Qeyri-stabil" deməkdir. Hər gün 08:30-da bütün aktiv cihazlar bu testdən keçir.

**Bu kompüterin şəbəkəsi:** cihazların çoxu birdən cavab verməsə, proqram şlüzü (və ya Settings-də yazılan yoxlama IP-lərini) yoxlayır. O da cavab vermirsə, monitorinq dayanır və şəbəkə qayıdanda özü davam edir.

Bu hədlərin və vaxtların çoxunu Settings-dən dəyişmək olar.

## Texniki iş rejimi

Kabel və ya avadanlıq işi zamanı seçilən cihazlar üçün bildiriş gəlmir, iş zamanı yaranan kəsilmələr də "Qeyri-stabil" sayılmır.

Proqramda "🛠 Texniki iş" düyməsi ilə, yaxud telefondan ntfy topic-inə mesaj yazmaqla idarə olunur:

| Mesaj | Nə edir |
|---|---|
| `texniki` | 60 dəqiqə, bütün cihazlar |
| `texniki 30` | 30 dəqiqə, bütün cihazlar |
| `texniki 30 ANBAR` | 30 dəqiqə, adında, IP-sində və ya kateqoriyasında "ANBAR" olanlar |
| `texniki 2saat 192.168.30.` | 2 saat, bu şəbəkədəki cihazlar |
| `bitdi` | Texniki işi bitirir və cihazları yoxlayır |
| `status` | Hazırkı vəziyyəti soruşur |

> **Məlum problem:** bu rejimin öz cavab mesajları (başladı, bitdi, `status` cavabı) telefona çatmır və növbədə qalaraq sonrakı bildirişləri 24 saata qədər saxlaya bilər. Texniki iş bitəndən və ya `status` yazandan sonra proqramı bağlayıb yenidən açın.

## Devices.csv

Cihaz siyahısı. Ayırıcı `;` işarəsidir, Excel-də açmaq olar.

| Sütun | Mənası |
|---|---|
| `IP` | Cihazın IP ünvanı (mütləq) |
| `YER` | Ad və ya yer. Boş olsa, proqram adı şəbəkədən tapmağa çalışır |
| `TIP` | Kateqoriya: `Access Point`, `Camera`, `Fingerprint`, `Printer`, `Switch` və ya özünüzün əlavə etdiyi. Tanınmayan ad "Other" qrupuna düşür. `Rezerv` və `Boş IP` cihaz sayılmır |
| `AKTIV` | `Xeyr` cihazı müvəqqəti söndürür; boş və ya `Bəli` aktivdir |

Proqram hər dəyişiklikdən əvvəl faylın nüsxəsini `backups/` qovluğuna yazır. Dəyişiklik edəndə faylı Excel-də bağlayın.

## Proqramın yaratdığı fayllar

| Fayl | İçində nə var |
|---|---|
| `Devices.csv` | Cihaz siyahısı |
| `settings.json` | Ayarlar, o cümlədən ntfy topic |
| `categories.json` | Əlavə etdiyiniz kateqoriyalar |
| `netmon_history.db` | Tarixçə bazası (`-wal` və `-shm` faylları da onundur) |
| `logs/` | Gündəlik yoxlama logları (14 gün saxlanılır) və xəta logları |
| `backups/` | `Devices.csv`-nin son 20 nüsxəsi |

**Proqramı başqasına verəndə bu faylları verməyin** (`categories.json` istisna olmaqla): içində cihazlarınız və topic var.

## Kod faylları

| Fayl | İşi |
|---|---|
| `main.py` | Proqramı açır; eyni vaxtda ikinci nüsxənin açılmasına icazə vermir |
| `gui.py` | Əsas pəncərə, cihaz cədvəli, dialoqlar, xəbərdarlıq pəncərəsi |
| `ui_table.py` | Cədvəlin özü: çəkilməsi, sıralama, sütun enləri |
| `ui_views.py` | Dashboard, Hadisələr, Hesabatlar, Rezerv IP, Auto Refresh və Settings ekranları |
| `ui_details.py` | Sağdakı cihaz detalları paneli |
| `monitor_engine.py` | Proqramın "beyni": avtomatik yoxlama, bildiriş qərarları, itki testi, gecə rejimi, gündəlik hesabat |
| `ping.py` | Paralel ping və itki testi |
| `netcheck.py` | Bu kompüterin öz şəbəkəsinin yoxlanması |
| `status_model.py` | Statusların hesablanma qaydaları |
| `device_history.py` | Ardıcıl xətaların sayılması; eyni kəsilmə üçün təkrar bildirişin qarşısını alır |
| `monitor_store.py` | Tarixçə bazası (SQLite) |
| `maintenance.py` | Texniki iş rejimi və telefon əmrləri |
| `push_notifier.py` | ntfy bildirişləri; göndərilməyənləri yenidən cəhd edir |
| `email_notifier.py` | E-poçt bildirişləri (standart söndürülüb, `config.py`-dən açılır) |
| `csv_reader.py`, `device_writer.py` | `Devices.csv`-ni oxuyur və yazır |
| `category_store.py` | Əlavə edilmiş kateqoriyalar |
| `hostname_resolver.py` | Adı boş olan cihazın adını şəbəkədən tapır |
| `settings_store.py`, `runtime_config.py` | Settings ekranındakı ayarları saxlayır və tətbiq edir |
| `safe_io.py` | Faylların təhlükəsiz yazılması və ehtiyat nüsxələr |
| `logger.py` | Loglar |
| `config.py` | Bütün standart dəyərlər |

## Problemlər və həlli

| Problem | Həlli |
|---|---|
| Telefona bildiriş gəlmir | Settings-də "Test bildirişi göndər". Topic telefonda eyni olmalıdır. Səbəb `logs/push_errors.log`-da yazılır |
| Texniki işdən sonra bildiriş gəlmir | Proqramı bağlayıb açın (yuxarıdakı "Məlum problem") |
| Cihazlar özü yoxlanmır | "Auto Refresh" ekranında həmin kateqoriya üçün aktiv qayda olmalıdır |
| "Fayl yazıla bilmədi" | `Devices.csv` Excel-də açıqdır, bağlayın |
| "Artıq işə salınıb" | Proqramın bir nüsxəsi açıqdır |
| Bütün cihazlar Offline | Kompüterin həmin şəbəkəyə çıxışını və VPN-i yoxlayın |
| Başqa xəta | `logs/app_errors.log` faylına baxın |
