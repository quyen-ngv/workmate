# Test tay — SELF-8: check `test_design` (bảng ca kiểm có kỹ thuật thiết kế)

## Điều kiện đầu
- Repo ở nhánh của SELF-8, `uv sync` đã chạy.
- Web `/team` chạy được; có một team và dự án nối repo.

## Ca 1 — CLI: test tự động của check (chạy được bằng lệnh)
1. Chạy `uv run pytest -q -p no:cacheprovider -n 2 tests/test_quality.py tests/test_stages.py -k "test_design or ac12 or ac14 or code_ticket"`.
2. Mong đợi: xanh (các test `test_ac1_…` đến `test_ac14_…` của `test_design`, và luồng `code` ở `test_stages.py` với AC-15).

## Ca 2 — thẻ duyệt plan hiện số ca theo loại (UI, AC-16)
1. Tạo ticket quy trình `code`, duyệt requirements có 2 AC không `[review]`.
2. Chờ AI viết plan, mở thẻ duyệt plan ở `/team`.
3. Mong đợi: danh sách check có dòng `test_design` kèm summary kiểu `4 ca kiểm cho 2 AC: 2 hợp lệ, 1 biên, 1 lỗi`; thứ tự check `outputs`, `plan_has_ac_map`, `test_design`, `plan_has_options`.

## Ca 3 — xoá ca biên/lỗi thì check hỏng nêu tên AC (UI, AC-16)
1. Ở plan chưa duyệt, dùng nút sửa tài liệu, xoá dòng `biên`/`lỗi` của một AC, rồi cho AI hoàn tất lại.
2. Mong đợi: trong nhật ký `stage_complete` thất bại, `test_design` nêu `AC-n chỉ có ca hợp lệ (thêm ca biên/lỗi, hoặc ghi 'AC-n: không có ca biên/lỗi: <lý do>')`; AI bổ sung ca hoặc dòng miễn có lý do, lần sau qua gate.

## Ca 4 — dòng miễn
1. Trong plan thêm `AC-n: không có ca biên/lỗi: chỉ đổi nhãn nút` (AC đó còn một ca `hợp lệ`).
2. Mong đợi: check qua, lý do hiện trong summary. Để lý do rỗng thì vẫn hỏng.

## Ca 5 — quy trình quick không đổi
1. Tạo ticket `quick`, xem danh sách check của bước plan.
2. Mong đợi: không có `test_design`.

## Kết quả chạy thật
- `uv run pytest -q -p no:cacheprovider -n 2` toàn bộ: 1767 passed, 1 failed lần đầu (`tests/test_access.py::test_access_asked_in_the_plan_is_approved_with_the_plan`, plan giả thiếu dòng TC, đã bổ sung dòng TC; chạy lại file đó: 4 passed).
- `uv run ruff check src tests`: All checks passed.
- Ca 2–5 (UI) chưa chạy tay trong phiên này; ca 1 chạy bằng lệnh như trên.
