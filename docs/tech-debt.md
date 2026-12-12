# Tech debt: backend

Danh sách nợ kỹ thuật đã biết của `backend/`, chưa xử lý. Nguồn: review bảo mật bằng Codex (chỉ đọc) ngày 2026-12-11, đã đối chiếu từng mục với code; cộng thêm các điểm còn dở ghi nhận trong lúc triển khai.

Mức độ là đánh giá sau khi đối chiếu, không phải mức Codex gán (Codex xếp cả 5 mục bảo mật là HIGH). Không có mục nào ở mức critical.

## Bảo mật và độ bền

| # | Vấn đề | Mức | Vị trí | Kịch bản | Hướng sửa |
|---|---|---|---|---|---|
| SEC-1 | WebSocket `/ws` không giới hạn số kết nối; client chậm bị loại khỏi danh sách broadcast nhưng socket vẫn mở | High | `app/realtime/hub.py` (`connect`, `broadcast`), `app/api/ws.py` | Mở hàng nghìn kết nối `/ws`: tốn socket, RAM, mỗi lần broadcast metrics (1 s) nhân theo số client. Ngoài ra client chậm quá `SEND_TIMEOUT_S` sẽ âm thầm ngừng nhận cập nhật mà không bị ngắt, FE không biết để kết nối lại | Giới hạn tổng số kết nối (và theo IP) trước khi `accept`; khi gửi lỗi/timeout thì `close()` socket thay vì chỉ `discard`; cân nhắc hàng đợi gửi có giới hạn cho từng client |
| SEC-2 | `rtsp_url` trả nguyên văn trong `GET /api/cameras` và `GET /api/cameras/{id}` | High khi API mở ra ngoài localhost | `app/schemas/camera.py` (`CameraRead.rtsp_url`) | URL dạng `rtsp://user:pass@host/...` lộ thông tin đăng nhập camera cho bất kỳ ai gọi được API (hiện chưa có auth) | Che password khi trả ra (`rtsp://user:***@host/...`); PATCH không gửi `rtsp_url` thì giữ nguyên giá trị cũ. Cần sửa FE kèm theo: `CameraForm` đang hiển thị và gửi lại `rtsp_url` |
| SEC-3 | Không giới hạn kích thước body HTTP | Medium–High | `app/main.py` (`FastAPI(...)`) | Gửi JSON rất lớn (kể cả chunked) tới `POST`/`PATCH /api/cameras`: body được đọc hết vào RAM trước khi validate | Đặt `max_body_size` (FastAPI 0.167 đã hỗ trợ) ở mức nhỏ, vd 64 KiB, trả `413` |
| SEC-4 | `GET /api/cameras` không phân trang, không giới hạn số camera được tạo | Medium | `app/services/cameras.py` (`list`, `create`) | Spam `POST /api/cameras` với `path` khác nhau, sau đó mỗi lần list phải nạp và serialize toàn bộ bảng | Thêm giới hạn số camera (hệ thống nhắm tới 32 kênh) hoặc `limit`/`offset` cho list. Nếu thêm phân trang phải cập nhật FE (`listCameras` đang nhận mảng) |
| SEC-5 | Compose dùng mật khẩu Postgres mặc định `orbro`; app kết nối bằng chính tài khoản superuser | Medium (dev) | `docker-compose.yml` (service `postgres`), `backend/.env.example` | Chỉ mở trên `127.0.0.1`, nhưng trên máy dùng chung, bất kỳ process nào cũng đăng nhập được với quyền superuser và đọc/xoá dữ liệu | Bắt buộc truyền mật khẩu (`${POSTGRES_PASSWORD:?}`); tạo role riêng không phải superuser cho app; đổi mật khẩu trên volume đã khởi tạo bằng giá trị mặc định |

## Chức năng còn dở

| # | Vấn đề | Vị trí | Ghi chú |
|---|---|---|---|
| FN-1 | Lần đo GPU đầu tiên sau khi khởi động trả `gpu: null` trên Intel | `app/metrics/gpu.py` (`IntelRc6Provider`) | Provider tính busy% từ chênh lệch RC6 giữa 2 lần đọc nên lần đầu chưa có số. Có thể đọc mồi một lần khi khởi tạo |
| FN-2 | `StatusRegistry` mới là stub: trạng thái suy ra từ `enabled` (`DISABLED` / `DISCONNECTED`) | `app/services/status.py` | Chờ phần stream gọi `set()` / `remove()` |
| FN-3 | Chưa có nơi gọi `CameraLogService.record()` | `app/services/camera_logs.py` | Chờ phần stream (supervisor) gửi log có cấu trúc |
| FN-4 | FE chưa khớp contract mới | `frontend/src/types.ts`, `src/api/*`, `CameraForm` | `Camera` thiếu `path`; `CameraEvent` → `CameraLog`; `listEvents` → `GET /api/cameras/logs` với `offset` + `path`, nhận `{items,total,limit,offset}`; WS `event` → `camera_log`; `RESOLUTION_OPTIONS` khớp enum mới |
| FN-5 | `MediaEngine` is a placeholder: no SourceBin / TrackBin / webrtcbin yet; graph commands raise `NotImplementedError` | `app/media/engine.py` | Bridge, `MediaService` and lifespan are done (docs/gstreamer_control_plane_threading.md). Next: SourceBin + watchdog + reconnect, then `add_source` for each enabled camera at startup (doc §5 step 4) |

## Môi trường

| # | Vấn đề | Ghi chú |
|---|---|---|
| ENV-1 | `uv` tạo venv bằng Python 3.14 thay vì 3.12 | `requires-python = ">=3.12"`, ruff kiểm theo chuẩn py312. Nếu cần cố định thì thêm `backend/.python-version` |
| ENV-2 | Dùng `postgres:16-alpine` thay vì 17 như kế hoạch ban đầu | Do mạng tải image chậm lúc triển khai; schema không phụ thuộc phiên bản |
