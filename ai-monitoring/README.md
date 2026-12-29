# PBL4 — Driver Monitoring

Điểm chạy chính: **`main.py`**. Luồng xử lý được tách từ
`main_integrated_v3_phone_test.py`. Mắt, ngáp và phát hiện hành vi dùng chung một
mô hình đa nhiệm, chỉ nạp **`models/best2.pt`** một lần.

## Cấu trúc

```text
main.py                            # CLI và khởi động
main_integrated_v3_phone_test.py    # Lệnh chạy cũ, chuyển sang main mới
pbl4/
  config.py                        # Camera, đường dẫn model, các ngưỡng
  application.py                   # Vòng lặp, khởi động/đóng tài nguyên
  camera.py                        # Chọn camera, đọc frame, fallback
  esp32.py                         # Stream đa luồng và tăng rõ ảnh ESP32
  pipeline.py                      # Điều phối FaceMesh → đầu → mắt → miệng
  results.py                       # Kết quả phân tích từng frame
  eyes.py                          # Crop mắt, head mắt dùng chung, bộ đếm thời gian
  mouth.py                         # Xác nhận ngáp từ head yawn theo thời gian
  head_pose.py                     # solvePnP, hiệu chuẩn, quay đầu
  driver_state.py                  # Tổng hợp trạng thái tài xế
  phone.py                         # YOLO: điện thoại
  unified_model.py                 # Dựng kiến trúc và nạp checkpoint đã cấu hình
  inference.py                     # Một instance chung cho scene và batch hai mắt
  qr.py                            # Đọc thông tin tài xế từ QR
  display.py                       # HUD, nhãn và thanh trạng thái
  diagnostics.py                   # Kiểm tra môi trường, không mở camera
models/                            # best2.pt đang dùng; best.pt là bản dự phòng
tools/                             # Train/evaluate và các thử nghiệm thủ công
tests/                             # Kiểm thử logic và điều phối với phần cứng giả lập
legacy/                            # Các chương trình cũ và README trước đây
assets/debug/                      # Ảnh debug trước đây ở thư mục gốc
haar cascade files/                # Tài nguyên cho bản CNN/Haar cũ
alarm.wav                          # Cảnh báo buồn ngủ (WAV PCM)
PBL4.zip                           # Gói gốc để đối chiếu
venv_backup/                       # Môi trường Python 3.11.4 hiện có
```

## Chạy

Từ thư mục gốc, dùng Python có sẵn các thư viện của dự án:

```powershell
python main.py --check
python main.py
python main.py --camera LAPTOP
python main.py --camera AUTO --esp32-ip 10.10.48.112
python main.py --camera LAPTOP --no-phone
```

Mặc định vẫn là ESP32 tại `10.10.48.112`. Sửa lâu dài trong `pbl4/config.py`;
các cờ dòng lệnh chỉ áp dụng cho lần chạy hiện tại.

- **C**: nhìn thẳng, giữ đầu ổn định và hiệu chuẩn góc đầu.
- **Q**: thoát và đóng camera/FaceMesh.
- Lệnh cũ `python main_integrated_v3_phone_test.py` cũng chạy chương trình mới.
- Các đường dẫn model của chương trình mới tính từ thư mục dự án, không phụ thuộc
  thư mục hiện tại của terminal.

## Một checkpoint cho ba tác vụ

- `models/best2.pt` được fine-tune từ bản gốc để nhận diện điện thoại và phân loại mắt.
- `models/best.pt` là bản dự phòng, giữ checkpoint đa nhiệm gốc từ
  `FILETRAINMODEL.zip` (trước đó mang tên `best_unified.pt` trong dự án).
- `UnifiedInference` nạp model một lần. Một lần suy luận ảnh toàn cảnh cho ra
  detection và yawn; hai crop mắt được chạy cùng một batch qua chính model đó.
- Không tải `drowsiness_model.pth`, `best_yolo11n.pt` hoặc `best_unified.pt` trong
  đường chạy `main.py`. Các file cũ vẫn được giữ để đối chiếu, có thể vắng mặt khi
  chạy bản mới. Không có fallback sang CNN nếu checkpoint đang dùng lỗi.
- Bộ nạp dựng kiến trúc YOLO11n bằng YAML đi kèm thư viện Ultralytics, nạp trọng số
  bằng `strict=True`. Không tải thêm trọng số từ mạng. Thuộc tính SPPF không có
  trong state_dict được đặt đúng theo checkpoint đã đối chiếu.
- Mắt: head `Closed/Open`, crop letterbox 224, RGB, giá trị 0–1. Chỉ phân tích khi
  góc đầu phù hợp. Hai mắt nhắm liên tục đủ 1,5 giây sẽ kích hoạt `DROWSY`
  và phát cảnh báo một lần cho đợt nhắm mắt. Cảnh báo dùng ESP32 khi có
  `PBL4_AUDIO_KEY`, hoặc `alarm.wav` trên Windows khi chạy riêng máy tính. Khi có phiên QR hợp lệ, hệ thống
  cũng gửi ảnh bằng chứng buồn ngủ theo luồng web hiện có.
- Ngáp: head `no_yawn/yawn`, ảnh letterbox 640. Một đợt ngáp cần confidence
  >= 0,5 và kéo dài ít nhất 2,5 giây. Ba đợt riêng biệt trong 5 phút hiện
  `TAKE A BREAK` để nhắc nghỉ. Ngáp không kích hoạt `DROWSY` hoặc lưu biên bản.
- Điện thoại: dùng detection head của cùng model. `--no-phone` tắt nhận diện
  điện thoại. Quét QR, mắt và ngáp vẫn hoạt động.
- MediaPipe FaceMesh vẫn chạy để lấy landmark/crop mắt và tính hướng đầu bằng
  solvePnP. MediaPipe có mô hình landmark nội bộ; “một model” ở đây là một
  checkpoint nhận diện hành vi do bạn train, không phải loại bỏ MediaPipe.
- Không còn sửa toàn cục `cv2.VideoCapture`, `cv2.imshow` hoặc biến `__main__`.
  Import `main` không mở camera hay tải checkpoint.

## Môi trường và kiểm tra

Đã xác nhận môi trường `venv_backup` dùng Python 3.11.4. Chạy bằng interpreter đó
để không chọn nhầm Python toàn hệ thống:

```powershell
.\venv_backup\Scripts\python.exe main.py --check
.\venv_backup\Scripts\python.exe main.py --camera LAPTOP
```

Camera USB đang được chọn bằng `LAPTOP_CAMERA_INDEX = 1` trong config.
Thư viện cần có: NumPy, OpenCV, PyTorch, torchvision, Ultralytics và MediaPipe
có `mp.solutions.face_mesh`. Đã kiểm tra với Ultralytics 8.4.183.

Kiểm thử logic không cần camera hoặc thư viện AI:

```powershell
python -m unittest discover -s tests -v
```

Kiểm thử model thật bằng ảnh có sẵn, không mở camera/cửa sổ:

```powershell
.\venv_backup\Scripts\python.exe -m tools.check_unified_inference
```

Kiểm thử này chặn việc đọc checkpoint nào khác ngoài model đã cấu hình, thử scene, hai mắt,
postprocessing và FaceMesh. Thêm `--compare-legacy` nếu muốn đối chiếu tensor/đầu ra
với bộ nạp cũ; chỉ chế độ đối chiếu này cần file trọng số nền cũ. Đã xác nhận đầu
ra ba nhánh tương đương bộ nạp cũ. Đây không phải đánh giá accuracy/FPS hay thử
camera USB trực tiếp.

## Công cụ và bản cũ

Chạy công cụ từ thư mục gốc để giữ đúng đường dẫn dataset cũ:

```powershell
python tools/train.py
python tools/evaluate.py
python tools/inspect_dataset.py
python tools/test_cam.py
```

`tools/test_*.py` là thử nghiệm thủ công, có thể mở camera hoặc tải trọng số khi
được chạy; chúng không thuộc bộ kiểm thử tự động trong `tests/`.

Các chương trình trước đây nằm trong `legacy/`. Ví dụ chạy bản V3 lưu trữ bằng
`python legacy/main_integrated_v3_phone_test.py` từ thư mục gốc. Đây là bản đối
chiếu, còn các thay đổi tiếp theo nên thực hiện trong `pbl4/`. README cũ nằm tại
`legacy/README.md`. Dataset không có trong gói hiện tại nên chưa chạy train/evaluate.

## Preview thời gian thực

Preview camera chạy riêng với một worker AI. Worker chỉ giữ frame mới nhất,
không xếp hàng frame cũ; các ngưỡng, kích thước đầu vào model và thuật toán nhận
 diện giữ nguyên. Nhịp lấy mẫu AI vẫn phụ thuộc phần cứng, nên có thể bỏ qua sự
kiện xảy ra giữa hai lần phân tích. Không tuyên bố AI chạy ở FPS của preview.

- Camera USB yêu cầu MJPEG, 640×480, 30 FPS (camera/backend có thể không chấp nhận).
- FPS trên HUD là tốc độ đọc ảnh camera; dòng AI là tốc độ xử lý và tuổi kết quả.
- Video web mặc định tối đa 15 FPS, dùng ảnh mới nhất và giữ nguyên tỷ lệ.
  Ảnh nhỏ giữ kích thước gốc; ảnh lớn được thu vừa 640×480 trước khi mã hóa JPEG.
- Khung nhỏ “Last AI frame” hiển thị ảnh đã phân tích; không vẽ box cũ đè lên
  vị trí người trên ảnh live. Kết quả quá 2 giây không hiển thị trạng thái trên HUD.
- ESP32 chỉ trả mỗi ảnh mới một lần; timeout 1,5 giây báo lỗi đọc thay vì dùng
  mãi một ảnh đóng băng. AUTO vẫn có thể chuyển sang webcam.
- C và Q giữ chức năng cũ; hiệu chuẩn được thực hiện trong worker để tránh race.
- Chưa xác nhận FPS camera thực tế. Benchmark offline trên ảnh đi kèm: CPU
  6 threads khoảng 9,7 AI FPS; 2 threads khoảng 8,7. Đã chọn 6 threads.
  Đây không phải tốc độ toàn hệ thống với camera/QR hoặc cam kết 24–60 FPS.

Chạy lại như cũ: `python main.py --camera LAPTOP`. Các cấu hình tốc độ nằm ở
cuối `pbl4/config.py`. Đo offline: `python -m tools.benchmark_pipeline`.

## Lưu bằng chứng vi phạm

Chạy `Data/AddAiDrivingEvents.sql` trong cơ sở dữ liệu MySQL của web, sau đó
khởi động lại ASP.NET. Dùng cấu hình khóa dịch vụ QR hiện có và chạy
`python main.py --camera ESP32 --web-stream`.

Sau khi quét QR hợp lệ, AI gửi ảnh từ khung hình vừa phân tích khi xác nhận một
đợt sử dụng điện thoại hoặc buồn ngủ. Web lưu thời điểm, tài xế, xe, phiên QR và
ảnh JPEG, rồi đưa biên bản vào hàng chờ duyệt.

Ảnh chờ gửi nằm trong `data/driving-events/` và được gửi lại khi web khả dụng,
kể cả sau khi khởi động lại AI. Tệp `.rejected` là bản gửi bị máy chủ từ chối
vĩnh viễn. Admin xem ảnh trong hồ sơ tài xế. Tài xế xem ảnh của mình trong
trang Điểm vi phạm. Hai vai trò đều có thể xem, tải ảnh và dùng mã sự kiện để đối chiếu.
Web ký thông tin tài xế, biển số và mã phiên ngay khi xác thực QR để ảnh gửi
muộn vẫn gắn với phiên đã xác thực, kể cả khi xe đã được phân công lại.

**Sử dụng điện thoại.** Sau khi xác thực QR, màn hình hiện `QR OK - move phone out of view`. Khi không thấy mã QR của tài xế và có ít nhất 1 giây liên tục
không phát hiện điện thoại, AI mới bật lại luật điện thoại. Từ lúc đó, lớp
`phone` xuất hiện liên tục ít nhất 1,5 giây qua nhiều mẫu sẽ ghi nhận một đợt. Web lưu ảnh, ID tài
xế, xe và thời điểm. Admin mở **Kiểm duyệt vi phạm** để duyệt hoặc không duyệt.
Tài xế xem ảnh và kết quả trong **Điểm vi phạm**. Dùng
`Data/AddPhoneViolationReview.sql` sau migration lưu ảnh đã có.

## Cảnh báo trên ESP32-CAM

Nạp sketch `PBL4_ESP32CAM_19FPS_ALERTS.ino` với board **AI Thinker ESP32-CAM**.
Trên cùng mạng Wi-Fi với ESP32, đặt biến `PBL4_AUDIO_KEY` bằng giá trị
`AUDIO_API_TOKEN` đã biên dịch vào firmware rồi chạy AI. Thay địa chỉ IP ví dụ
bằng IP hiện tại của ESP32.

```powershell
$env:PBL4_AUDIO_KEY = Read-Host 'Nhập khóa AUDIO_API_TOKEN của firmware'
.\venv_backup\Scripts\python.exe main.py --camera ESP32 --esp32-ip 172.20.10.4 --web-stream
```

| Tín hiệu | Lệnh ESP32 | Đầu ra |
| --- | --- | --- |
| Điện thoại đã xác nhận | `phone` | LED đỏ nháy và phát `/mp3/0002.mp3` |
| Hai mắt nhắm đủ 1,5 giây | `drowsy` | LED đỏ nháy và phát `/mp3/0001.mp3` |
| Quay đầu đủ 5 giây sau khi xác nhận hướng | `inattentive_gaze` | Chỉ phát `/mp3/0003.mp3` |
| Ngáp đã xác nhận từ 2,5 giây | `yawn` | Chỉ nháy LED đỏ |
| Ngáp đủ 3 đợt trong 5 phút (`TAKE A BREAK`) | `take_a_break` | LED đỏ nháy và phát `/mp3/0004.mp3` |

Lệnh cảnh báo đi qua cổng 80 và dùng hàng đợi riêng. Dòng `accepted by ESP32`
xác nhận firmware đã nhận lệnh vào hàng đợi. LED tự về trạng thái chờ sau
10 giây và firmware giữ khoảng cách tối thiểu 20 giây giữa hai lần phát
cùng một track cảnh báo. Chỉ điện thoại và buồn ngủ gửi ảnh bằng chứng
khi có phiên QR hợp lệ. Bỏ `--web-stream` nếu chỉ cần thử phần cứng.

## Kiểm tra khôi phục video ESP32 trên web

1. Khởi động MySQL và dự án ASP.NET ở `localhost:5005` với cấu hình khóa dịch vụ
   đang dùng. Khởi động lại ASP.NET sau khi cập nhật controller.
2. Trong thư mục AI, giữ các biến môi trường QR/stream hiện có và chạy:

   ```powershell
   .\venv_backup\Scripts\python.exe main.py --camera ESP32 --web-stream
   ```

3. Quét QR tài xế đã được phân công xe. Đăng nhập Admin và mở trang chi tiết
   đúng xe. Theo dõi hình trong 10–15 phút. Thử ngắt rồi nối lại đường truyền
   ESP32 trong phiên này. Kiểm tra hình tự trở lại mà không tải lại trang hoặc
   quét lại QR.
4. Đối chiếu dòng `[VIDEO]` mỗi 5 giây và FPS trong khung video web. `camera`
   đếm JPEG camera giải mã thành công, `AI` đếm lượt xử lý hoàn tất, `preview`
   đếm ảnh mới đưa lên cửa sổ, `web_encode` đếm JPEG xuất từ FastAPI. FPS trong
   web đếm JPEG được trình duyệt giải mã. `age(s)` đo từ thời điểm nhận/đưa frame
   vào từng tầng trên laptop. Các bộ đếm timeout và reconnect thuộc kết nối ESP32.

Khi ESP32 mất hình ngắn, trình đọc tự kết nối lại và giữ mã phiên QR. FastAPI
chờ ảnh mới tối đa 8 giây trên kết nối MJPEG đang mở. Trình duyệt tự lấy lại
trạng thái và mở luồng mới khi HTTP kết thúc hoặc không còn nhận được ảnh.
