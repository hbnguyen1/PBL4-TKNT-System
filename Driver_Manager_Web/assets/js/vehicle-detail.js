
// ======================================
// 1. CẤU HÌNH API
// ======================================

const API_BASE = "";

const plate = new URLSearchParams(
  window.location.search
).get("plate");

const form = document.getElementById("form-vehicle-detail");
const saveBtn = document.getElementById("btn-save");
const deleteBtn = document.getElementById("btn-delete");
const driverSelect = document.getElementById("inp-driver");
const messageBox = document.getElementById("form-message");

let currentVehicle = null;


// ======================================
// HÀM HIỂN THỊ THÔNG BÁO
// ======================================

function showMessage(text, isError = false) {
  messageBox.style.display = "block";
  messageBox.style.color = isError ? "#dc2626" : "#15803d";
  messageBox.textContent = text;
}


// ======================================
// HÀM GỌI API BACKEND
// ======================================

async function apiRequest(path, options = {}) {
  const response = await fetch(API_BASE + path, {
    credentials: "same-origin",
    ...options
  });

  const data = await response.json().catch(() => null);

  if (!response.ok) {
    throw new Error(
      data?.message ||
      data?.detail ||
      `API báo lỗi HTTP ${response.status}`
    );
  }

  return data;
}


// ======================================
// 2. TẢI THÔNG TIN XE
// ======================================

async function loadVehicle() {
  if (!plate) {
    showMessage("Không có biển số xe trong đường dẫn.", true);
    return;
  }

  try {
    const vehicle = await apiRequest(
      "/api/vehicles/" + encodeURIComponent(plate)
    );

    currentVehicle = vehicle;

    document.getElementById("header-plate").textContent =
      vehicle.licensePlate;

    document.getElementById("inp-plate").value =
      vehicle.licensePlate ?? "";

    document.getElementById("inp-name").value =
      vehicle.vehicleName ?? "";

    document.getElementById("inp-route").value =
      vehicle.route ?? "";

    await loadDrivers(vehicle.driverId);

    saveBtn.disabled = false;
    deleteBtn.disabled = false;

  } catch (error) {
    console.error(error);

    showMessage(
      "Không thể tải thông tin xe: " + error.message,
      true
    );
  }
}


// ======================================
// 3. TẢI DANH SÁCH TÀI XẾ
// ======================================

async function loadDrivers(selectedDriverId) {
  driverSelect.innerHTML = "";

  try {
    const [drivers, vehicles] = await Promise.all([
      apiRequest("/api/drivers"),
      apiRequest("/api/vehicles")
    ]);

    if (!Array.isArray(drivers) || !Array.isArray(vehicles)) {
      throw new Error("Danh sách API không hợp lệ");
    }

    // Tài xế chưa phân công
    driverSelect.add(
      new Option("-- Chưa phân công tài xế --", "")
    );

    for (const driver of drivers) {
      // Kiểm tra tài xế đang phụ trách xe khác
      const assignedVehicle = vehicles.find(v =>
        v.driverId === driver.id &&
        v.licensePlate !== plate
      );

      const isCurrentDriver =
        driver.id === selectedDriverId;

      // Không cho chọn tài xế bị đình chỉ
      // hoặc đang phụ trách xe khác
      const unavailable =
        !isCurrentDriver &&
        (driver.isSuspended || assignedVehicle);

      const label =
        `${driver.id} (${driver.fullName})` +
        (driver.isSuspended ? " - Đình chỉ" : "") +
        (assignedVehicle
          ? ` - Đang phụ trách ${assignedVehicle.licensePlate}`
          : "");

      const option = new Option(label, driver.id);
      option.disabled = Boolean(unavailable);

      driverSelect.add(option);
    }

    // Hiển thị tài xế hiện tại của xe
    if (selectedDriverId) {
      const found = [...driverSelect.options].some(
        option => option.value === selectedDriverId
      );

      if (!found) {
        driverSelect.add(
          new Option(
            `${selectedDriverId} (Không tìm thấy hồ sơ)`,
            selectedDriverId
          )
        );
      }

      driverSelect.value = selectedDriverId;
    } else {
      driverSelect.value = "";
    }

    driverSelect.disabled = false;

  } catch (error) {
    console.error(error);

    driverSelect.innerHTML = "";

    driverSelect.add(
      new Option("Không tải được danh sách tài xế", "")
    );

    driverSelect.disabled = true;

    showMessage(
      "Không thể tải danh sách tài xế: " + error.message,
      true
    );
  }
}


// ======================================
// 4. LƯU THÔNG TIN XE
// ======================================

form.addEventListener("submit", async function(event) {
  event.preventDefault();

  if (!currentVehicle || !form.reportValidity()) {
    return;
  }

  const newDriverId = driverSelect.disabled
    ? (currentVehicle.driverId || null)
    : (driverSelect.value || null);

  const updatedVehicle = {
    licensePlate: currentVehicle.licensePlate,
    vehicleName: document.getElementById("inp-name").value.trim(),
    route: document.getElementById("inp-route").value.trim() || null,
    deviceInfo: currentVehicle.deviceInfo ?? null,
    driverId: newDriverId
  };

  saveBtn.disabled = true;
  showMessage("Đang lưu thông tin xe...");

  try {
    // Bước 1: Cập nhật thông tin xe
    await apiRequest(
      "/api/vehicles/" +
      encodeURIComponent(currentVehicle.licensePlate),
      {
        method: "PUT",
        headers: {
          "Content-Type": "application/json"
        },
        body: JSON.stringify(updatedVehicle)
      }
    );

    // Bước 2: Phân công tài xế nếu thay đổi
    const oldDriverId = currentVehicle.driverId || null;

    if (newDriverId !== oldDriverId) {
      await apiRequest(
        "/api/vehicles/" +
        encodeURIComponent(currentVehicle.licensePlate) +
        "/assign",
        {
          method: "PATCH",
          headers: {
            "Content-Type": "application/json"
          },
          body: JSON.stringify({
            driverId: newDriverId
          })
        }
      );
    }

    showMessage("Lưu thông tin xe thành công!");

    // Tải lại dữ liệu từ MySQL
    await loadVehicle();

  } catch (error) {
    console.error("Lỗi lưu xe:", error);

    showMessage(
      "Lỗi khi lưu: " + error.message +
      ". Hãy tải lại trang để kiểm tra dữ liệu.",
      true
    );

  } finally {
    saveBtn.disabled = false;
  }
});


// ======================================
// 5. XÓA PHƯƠNG TIỆN
// ======================================

deleteBtn.addEventListener("click", async () => {
  if (!currentVehicle) return;

  const currentPlate = currentVehicle.licensePlate;

  const confirmed = confirm(
    `Bạn có chắc muốn xóa xe ${currentPlate}?\n` +
    "Thao tác này không thể hoàn tác."
  );

  if (!confirmed) return;

  deleteBtn.disabled = true;
  saveBtn.disabled = true;

  showMessage("Đang xóa phương tiện...");

  try {
    await apiRequest(
      "/api/vehicles/" + encodeURIComponent(currentPlate),
      {
        method: "DELETE"
      }
    );

    alert(`Đã xóa xe ${currentPlate} thành công!`);

    window.location.href = "vehicles.html";

  } catch (error) {
    console.error("Lỗi xóa xe:", error);

    showMessage(
      "Không thể xóa xe: " + error.message,
      true
    );

    deleteBtn.disabled = false;
    saveBtn.disabled = false;
  }
});


// ======================================
// 6. AI STREAM (qua ASP.NET proxy)
// ======================================
const camera = document.getElementById("esp32-camera");
const camStatus = document.getElementById("cam-status");
const calibrateBtn = document.getElementById("btn-calibrate");
let cameraController = null;
let cameraLoopRunning = false;
let cameraPageActive = true;
let currentImageUrl = null;

function setCameraStatus(label, fps = null) {
  if (camStatus.textContent.trim() !== label) camStatus.textContent = label;
  camStatus.classList.toggle("vehicle-detail-iot-card__status--live", fps !== null);
  camStatus.title = fps === null ? "" : `${fps.toFixed(1)} FPS`;
}

function clearStream() {
  camera.hidden = true;
  camera.removeAttribute("src");
  if (currentImageUrl) URL.revokeObjectURL(currentImageUrl);
  currentImageUrl = null;
}

if (calibrateBtn) {
  calibrateBtn.addEventListener("click", async () => {
    if (!plate) return;
    calibrateBtn.disabled = true;
    try {
      await apiRequest(`/api/ai-stream/vehicles/${encodeURIComponent(plate)}/calibrate`, {
        method: "POST"
      });
      showMessage("Đã gửi yêu cầu hiệu chuẩn. Tài xế giữ nhìn thẳng ~1 giây để tự chốt góc chuẩn.");
    } catch (error) {
      showMessage("Không thể hiệu chuẩn từ xa: " + error.message, true);
    } finally {
      calibrateBtn.disabled = false;
    }
  });
}

// StreamHub sends a Content-Length for each JPEG. Read complete parts so an
// ended HTTP response is visible even if the last image decoded successfully.
async function* readJpegs(body, boundary) {
  const reader = body.getReader();
  const decoder = new TextDecoder();
  let pending = new Uint8Array();
  let imageLength = null;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) return;
      const bytes = new Uint8Array(pending.length + value.length);
      bytes.set(pending);
      bytes.set(value, pending.length);
      pending = bytes;
      while (pending.length) {
        if (imageLength === null) {
          const header = decoder.decode(pending.subarray(0, 2048));
          const end = header.indexOf("\r\n\r\n");
          if (end < 0) {
            if (pending.length >= 2048) throw new Error("Invalid MJPEG header");
            break;
          }
          const fields = header.slice(0, end).trimStart();
          const length = fields.match(/^Content-Length:\s*(\d+)\s*$/im);
          imageLength = length ? Number(length[1]) : 0;
          if (!fields.startsWith(`--${boundary}\r\n`) || imageLength < 1 || imageLength > 2 * 1024 * 1024)
            throw new Error("Invalid MJPEG part");
          pending = pending.subarray(end + 4);
        }
        if (pending.length < imageLength) break;
        yield pending.slice(0, imageLength);
        pending = pending.subarray(imageLength);
        imageLength = null;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}

async function watchCamera() {
  if (cameraLoopRunning || !cameraPageActive || document.hidden || !plate) return;
  cameraLoopRunning = true;
  const vehicleUrl = `/api/ai-stream/vehicles/${encodeURIComponent(plate)}`;
  try {
    while (cameraPageActive && !document.hidden) {
      const controller = new AbortController();
      cameraController = controller;
      const options = { cache: "no-store", credentials: "same-origin", signal: controller.signal };
      let timeout = setTimeout(() => controller.abort(), 6000);
      let waiting;
      let blanking;
      let retryDelay = 700;
      const frameTimes = [];
      function watchForFrame() {
        clearTimeout(timeout);
        clearTimeout(waiting);
        clearTimeout(blanking);
        waiting = setTimeout(() => {
          setCameraStatus("ĐANG CHỜ HÌNH");
        }, 2500);
        blanking = setTimeout(() => {
          clearStream();
          setCameraStatus("ĐANG CHỜ HÌNH");
        }, 5000);
        timeout = setTimeout(() => controller.abort(), 11000);
      }
      try {
        const response = await fetch(`${vehicleUrl}/status`, options);
        if (response.status === 401 || response.status === 403) {
          setCameraStatus("CẦN ĐĂNG NHẬP");
          return;
        }
        const data = response.ok ? await response.json() : null;
        if (calibrateBtn) calibrateBtn.hidden = !data?.active;
        if (!data?.ready || !data.sessionId) {
          setCameraStatus("ĐANG CHỜ HÌNH");
          retryDelay = 1200;
        } else {
          const stream = await fetch(`${vehicleUrl}/stream?sessionId=${encodeURIComponent(data.sessionId)}`, options);
          const boundary = /boundary="?([^";\s]+)/i.exec(stream.headers.get("Content-Type") || "")?.[1];
          if (!stream.ok || !stream.body || !boundary) throw new Error("AI stream unavailable");
          watchForFrame();
          for await (const jpeg of readJpegs(stream.body, boundary)) {
            if (controller.signal.aborted) break;
            const previousUrl = currentImageUrl;
            currentImageUrl = URL.createObjectURL(new Blob([jpeg], { type: "image/jpeg" }));
            camera.src = currentImageUrl;
            if (previousUrl) URL.revokeObjectURL(previousUrl);
            await camera.decode();
            if (controller.signal.aborted) break;
            camera.hidden = false;
            watchForFrame();
            const now = performance.now();
            frameTimes.push(now);
            while (frameTimes.length > 1 && now - frameTimes[0] > 5000) frameTimes.shift();
            const elapsed = now - frameTimes[0];
            const fps = elapsed > 0 ? (frameTimes.length - 1) * 1000 / elapsed : 0;
            setCameraStatus("ĐANG NHẬN HÌNH", fps);
          }
          setCameraStatus("ĐANG KẾT NỐI LẠI");
        }
      } catch {
        if (calibrateBtn) calibrateBtn.hidden = true;
        setCameraStatus("ĐANG KẾT NỐI LẠI");
      } finally {
        clearTimeout(timeout);
        clearTimeout(waiting);
        clearTimeout(blanking);
        controller.abort();
        cameraController = null;
        clearStream();
      }
      if (cameraPageActive && !document.hidden)
        await new Promise(resolve => setTimeout(resolve, retryDelay));
    }
  } finally {
    cameraLoopRunning = false;
  }
}

window.addEventListener("pagehide", () => {
  cameraPageActive = false;
  cameraController?.abort();
  clearStream();
});
window.addEventListener("pageshow", () => {
  cameraPageActive = true;
  watchCamera();
});
document.addEventListener("visibilitychange", () => {
  if (document.hidden) cameraController?.abort();
  else watchCamera();
});
watchCamera();


// ======================================
// 7. KHỞI ĐỘNG TRANG
// ======================================

loadVehicle();
