import cv2
import time

# ============================================================
# ESP32-CAM IP
# ============================================================

ESP32_IP = "192.168.1.19"   # <-- ĐỔI THÀNH IP CỦA BẠN

url = f"http://{ESP32_IP}:81/stream"

print("Starting...")
print("Stream:", url)

cap = cv2.VideoCapture(url)

cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

if not cap.isOpened():
    print("ERROR: Cannot open ESP32-CAM stream!")
    exit()

print("Camera opened successfully!")

# ============================================================
# TEST
# ============================================================

frame_count = 0
start_time = time.perf_counter()

while True:

    ret, frame = cap.read()

    if not ret:
        print("Cannot read frame from ESP32-CAM")
        continue

    frame_count += 1

    # FPS tính mỗi 10 frame
    if frame_count % 10 == 0:

        elapsed = time.perf_counter() - start_time

        if elapsed > 0:
            fps = frame_count / elapsed
        else:
            fps = 0

        cv2.putText(
            frame,
            f"FPS: {fps:.1f}",
            (20, 40),
            cv2.FONT_HERSHEY_SIMPLEX,
            1,
            (0, 255, 0),
            2
        )

    cv2.imshow(
        "ESP32-CAM Test",
        frame
    )

    # Q hoặc ESC để thoát
    key = cv2.waitKey(1) & 0xFF

    if key == ord('q') or key == 27:
        print("Stopping...")
        break


cap.release()
cv2.destroyAllWindows()

print("Test finished.")