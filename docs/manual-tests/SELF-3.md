# Test tay — SELF-3: lệnh `on_edit` chạy sau mỗi lần AI sửa file

Khoá `on_edit` trong profile dự án: một argv có `{file}`, chạy sau Write / Edit / MultiEdit / NotebookEdit; lỗi (exit khác 0)
quay lại cho AI trong cùng lượt qua `additionalContext` (Claude). Kiro chỉ chạy lệnh và ghi sự kiện, ghi chú không về model.

## A. Chạy bằng lệnh (CLI)

Điều kiện đầu: đã `uv sync`, đứng ở thư mục gốc repo.

Bước: tạo thư mục tạm có `bad.py` chứa `import os`, rồi chọn lệnh và chạy nó như `after_tool` làm
(`edit_command` chọn lệnh, `run_argv` chạy) với profile `{"on_edit": ["ruff", "check", "--no-cache", "{file}"], "on_edit_files": ["*.py"]}`.

Kết quả chạy thật (2026-12-15):

| Ca | Mong đợi | Thực tế |
|---|---|---|
| `Edit bad.py` | argv `ruff check --no-cache bad.py`, exit 1, output nêu F401 | đúng: exit 1, `F401 [*] 'os' imported but unused --> bad.py:1:8` |
| `Edit ../x.py` (ra ngoài worktree) | không chạy (`None`) | `None` |
| `Read bad.py` | không chạy (`None`) | `None` |

Test tự động: `uv run pytest -q -p no:cacheprovider -n 0 tests/test_on_edit.py` (38 test, mỗi AC 1–9 có test; AC-10 có test API lưu / mở lại / xoá).

## B. CLI cấu hình

1. `project set <id> --profile '{"on_edit": ["uv","run","ruff","check","{file}"], "on_edit_files": ["src/**/*.py"]}'`
   - Mong đợi: lưu được. Bỏ `{file}` thì bị từ chối 422 nói thiếu `{file}`.

## C. Trên giao diện (UI) — AC-10

Điều kiện đầu: Minions chạy, có một dự án.

1. Cài đặt → dự án: thấy trường "Lệnh sau mỗi lần sửa file" (cạnh "Lệnh lint") và "Chỉ chạy cho file (glob)".
2. Nhập `uv run ruff check {file}` và glob `src/**/*.py, tests/**/*.py`, bấm Lưu.
   - Mong đợi: toast "Đã lưu"; tải lại trang thì hai trường còn nguyên giá trị.
3. Nhập `uv run ruff check` (thiếu `{file}`), Lưu.
   - Mong đợi: báo lỗi 422 "cần {file}", không lưu.
4. Xoá cả hai trường, Lưu, tải lại.
   - Mong đợi: hai trường trống; profile không còn khoá `on_edit`.

## D. Giao ticket thật — AC-11 (người chạy, ghi kết quả vào đây)

1. Cấu hình dự án như bước C.2 nhưng dùng một rule lint chặt (hoặc lệnh luôn thoát 1).
2. Giao ticket quick yêu cầu thêm một hàm; ở giai đoạn build xem dòng hoạt động.
   - Mong đợi: có dòng "🪝 on_edit: báo lỗi ở <file>" (đỏ) khi lệnh lỗi, "sạch ở <file>" khi đạt.
3. AI sửa lỗi ở lần sửa kế tiếp, trước khi check `repo:lint` chạy.
4. Xoá trường cấu hình; giao lại việc: không còn dòng 🪝.
5. Lệnh sai tên (vd. `khong-co {file}`): dòng "🪝 on_edit: không chạy được …", AI không nhận ghi chú lỗi, lượt vẫn chạy.

Kết quả chạy thật của D: chưa chạy trong môi trường build (không có Claude thật); người kiểm tay ghi tại gate.
