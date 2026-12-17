# Test tay — SELF-9: check `tests_catch_change` (test mới phải đỏ khi bỏ phần code vừa sửa)

## Điều kiện đầu
- Repo ở nhánh của SELF-9, `uv sync` đã chạy.
- Web `/team` chạy được; dự án nối một repo mẫu có lệnh `test` trong profile.

## Ca 1 — CLI: test tự động của check (chạy được bằng lệnh)
1. Chạy `uv run pytest -q -p no:cacheprovider -n 0 tests/test_tests_catch_change.py`.
2. Mong đợi: xanh (AC-1 đến AC-12: đỏ trên code cũ, `assert True` hỏng, cây trả về HEAD, dòng miễn, các ca skipped, file thêm/xoá/đổi tên, `test_glob`, đăng ký ở `stage.py`).

## Ca 2 — sửa một hàm có test thật (UI, AC-13)
1. Tạo ticket quy trình `code` sửa một hàm của repo mẫu; duyệt requirements và plan.
2. Khi bước Làm hoàn tất, mở ticket ở `/team`.
3. Mong đợi: danh sách check có `tests_catch_change` màu xanh, summary `test đỏ khi bỏ phần code thay đổi (exit N)`, đứng sau `coverage_changed_lines`.

## Ca 3 — test giả (AC-13)
1. Trong repo mẫu, thêm test `assert True` cho phần sửa rồi cho AI hoàn tất bước Làm.
2. Mong đợi: `tests_catch_change` đỏ, summary `test vẫn qua khi bỏ phần code thay đổi …`, gợi ý thêm assert hoặc dòng miễn.

## Ca 4 — refactor thuần có dòng miễn (AC-13)
1. Ghi vào handoff `không cần test đỏ: refactor thuần, hành vi không đổi`; test vẫn qua trên code cũ.
2. Mong đợi: check xanh, summary có ⚠️ và lý do. Để lý do rỗng thì check vẫn đỏ.

## Ca 5 — cây làm việc sau check (AC-13)
1. Sau mỗi ca trên, mở thư mục worktree của ticket, chạy `git status` và `git rev-parse HEAD`.
2. Mong đợi: `git status` sạch, HEAD không đổi.
3. Nếu tiến trình office bị giết đúng lúc check chạy, cây có thể còn ở trạng thái code cũ: chạy `git checkout HEAD -- .` rồi gọi `stage_complete` lại.

## Ca 6 — quick không đổi
1. Tạo ticket `quick`, xem danh sách check.
2. Mong đợi: không có `tests_catch_change`.

## Kết quả chạy thật
- `uv run pytest -q -p no:cacheprovider -n 0 tests/test_tests_catch_change.py`: 20 passed.
- `uv run pytest -q -p no:cacheprovider -n 2` toàn bộ: 1789 passed, 1 skipped.
- `uv run ruff check src tests`: All checks passed.
- Ca 2 đến 5 trên web chưa chạy (cần người làm theo, AC-13 là [review]).
