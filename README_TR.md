# Pardus Miracast Alıcı (WFD-Sink)

Pardus işletim sistemi ve ETAP etkileşimli tahtalar için geliştirilmiş, **NetworkManager uyumlu** yerel **Miracast (Wi-Fi Display Sink)** ekran yansıtma alıcısıdır.

## Öne Çıkan Özellikler
- **NetworkManager ile Uyumlu:** MiracleCast'in aksine `NetworkManager` ve `wpa_supplicant` servislerini durdurmaz, `systemd-networkd` gerektirmez ve normal Wi-Fi internet bağlantınızı kesmez. Yalnızca aktif oturum süresince `p2p-dev-*` ve geçici `p2p-*` grup arayüzlerini izole edip durdurulduğunda geri yükler.
- **Gerçek WFD-Sink Protokol Yığını:**
  - `fi.w1.wpa_supplicant1` D-Bus üzerinden `WFDIEs` (Primary Sink, 7236 kontrol portu) yayını ve P2P dinleme/otonom GO modu
  - Hem Group Owner (`192.168.49.1` + izole `dnsmasq --port=0`) hem P2P Client rolü desteği
  - Parçalı TCP okumaları, `M1–M8`, `M13 (wfd_idr_request)` ve `M16` keepalive destekli Reverse-RTSP durum makinesi
- **Gömülü GStreamer GTK 3 Oynatıcı:** `gtksink` ile pencere içinde canlı H.264 video + AAC/LPCM ses oynatma, tam ekran (`F11`), ses kontrolü, uyku engelleme, kare yenileme (IDR) ve video döndürme (`videoflip`).
- **ETAP Etkileşimli Tahta Özellikleri:**
  - Tam ekranda tek dokunuşla açılan dokunmatik kontrol çubuğu (Tam Ekrandan Çık / Döndür / Kare Yenile / Sessiz / Bağlantıyı Kes)
  - Sınıf güvenliği için **Öğretmen Onayı + Güvenilen Cihazlar Listesi** (`~/.config/pardus/pardus-miracast-sink/trusted_devices.json`)
  - Yansıtma başlayınca otomatik tam ekran ve oturum açılışında otomatik dinleme (`--autostart`) desteği
- **Yerel Ağ / Doğrudan Bağlantı Modu:** P2P donanımı olmayan makinelerde doğrudan IP:Port üzerinden WFD kaynağı testi.

## Çalıştırma
Yardımcı süreç root olarak Unix soketi dinler (`/run/pardus-miracast-sink/control.sock`). Servis kullanıcı oturum açmadan başlayabildiği için soket bağlantıya açık oluşturulur; her bağlantıda Linux çekirdeğinin bildirdiği kullanıcı kimliği kontrol edilir ve yalnızca root ile tespit edilen masaüstü oturumu komut gönderebilir. Pencere polkit sormaz. Sokete bağlanır, telefon hazır olunca RTSP akışını kendisi açar.

Kurulu pakette:

```bash
sudo systemctl enable --now pardus-miracast-sink
pardus-miracast-sink
```

Kaynak ağacından, kendi kullanıcınla denemek için:

```bash
sudo python3 src/p2p/wfd_p2p_daemon.py
./pardus-miracast-sink
```

Pencerede Alıcıyı Başlat. Telefonda Ekran yansıt / Smart View / Win+K ile görünen tahta adını seç. Onay penceresi çıkarsa kabul et. Görüntü bu pencerede açılır. Aynı Wi-Fi ağına gerek yok; bağlantı Wi-Fi Direct üzerinden kurulur.

`pytest` RTSP, GStreamer ve bu soketi dener. `wpa_supplicant` ve gerçek P2P grup kurulumunu taklit etmez. O kısım yalnızca telefonla doğrulanır.

## Geliştirme ve Paketleme
```bash
sudo apt install debhelper dh-python python3-setuptools gettext \
  python3-gi python3-dbus gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 \
  gir1.2-gst-plugins-base-1.0 gstreamer1.0-gtk3 gstreamer1.0-plugins-bad \
  gstreamer1.0-libav wpasupplicant network-manager iw dnsmasq-base python3-pytest

pytest
dpkg-buildpackage -us -uc -b
```
