# Check `test_design`: phần đã làm và phần còn lại (SELF-8)

## Đã làm
- `checks.py`: `read_test_plan`, `test_cases(plan)`, `check_test_design` (đăng ký `BUILTIN["test_design"]`).
- `stage.py`: bước `plan` của `code` chạy `outputs, plan_has_ac_map, test_design, plan_has_options`.
- `prompt_pack.py`: mục 4 của bước `plan` nêu năm loại ca, luật và gợi ý chọn kỹ thuật.
- Chỉ đọc nhãn loại; không kiểm ca `biên` có thật ở biên.

## Chưa làm (làm sau)
- `ac_coverage` ở bước Làm đòi mỗi `TC-n` xuất hiện trong tên/annotation test (ISTQB CTFL 4.5.3, ATDD).
- Bảng pairwise cho AC từ 3 tham số (NIST ACTS).
- Bảng quyết định trong requirements khi AC có nhiều điều kiện (ISTQB 4.2.3).
- Property-based test cho ca `biên` (cần dependency ở repo đích).
- Cột kỹ thuật cho mẫu `test.md` của bộ chuẩn tài liệu (flow epic).
- Cách khác: đưa luật vào pack `doccore` (phương án B của plan).
- Template quy trình tuỳ chỉnh có danh sách checks riêng không tự có `test_design`; thêm tay nếu cần.
