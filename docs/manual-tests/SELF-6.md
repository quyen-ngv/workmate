# Test tay — SELF-6: mỗi BR của spec phải kèm ví dụ cụ thể

## Điều kiện đầu
- Repo ở nhánh của SELF-6, `uv sync` đã chạy.
- Pack mặc định `default` phiên bản 3.

## Ca 1 — CLI: pack hợp lệ (chạy được bằng lệnh)
1. Chạy `uv run pytest -q -p no:cacheprovider tests/test_docpack.py -k pack_check`.
2. Mong đợi: xanh; đầu ra lệnh pack có `Pack 'default' v3 hợp lệ`.

## Ca 2 — spec thiếu ví dụ bị báo (UI / MCP)
1. Tạo ticket epic, đi tới stage "Chốt nghiệp vụ", mở `spec.T-1`.
2. Xoá các dòng `Ví dụ …:` dưới một BR, lưu, chạy lại check (UI) hoặc gọi `doc_check` (MCP).
3. Mong đợi: `doc_rules` đỏ, có `R-BR-EXAMPLE` mức error nêu đúng BR đó, thông báo "có 0 dòng … Ví dụ".

## Ca 3 — thêm ví dụ thì hết báo
1. Dưới BR đó thêm `Ví dụ 1: đơn 2.000.000đ, hạng Bạc → giảm 100.000đ`, lưu, chạy lại check.
2. Mong đợi: hết finding `R-BR-EXAMPLE`.

## Ca 4 — mẫu
1. Gọi `doc_template("spec")`.
2. Mong đợi: mục 4 có `Ví dụ 1:` và `Ví dụ 2:` nằm trước `Truy vết:` của BR-1.

## Ca 5 — pack con hạ mức
1. Pack riêng `extends: default`, khai `rules: {R-BR-EXAMPLE: {severity: warn}}`.
2. Mong đợi: spec thiếu ví dụ chỉ bị cảnh báo, không chặn.

## Kết quả chạy thật
- `uv run pytest -q -p no:cacheprovider -n 2`: 1751 passed trước khi sửa fixture; các file doc (`test_docflow`, `test_docpack`, `test_docweb`, `test_docstandard`, `test_doccore`): 113 passed sau khi sửa. Toàn bộ chạy lại ở stage_complete.
- `uv run ruff check src tests`: All checks passed.
- Test tự động của luật: `tests/test_docstandard.py` (các test `test_ac1_…` đến `test_ac9_…`).
