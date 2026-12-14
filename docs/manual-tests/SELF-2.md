# Test tay — SELF-2: bắt từ mơ hồ trong AC bằng check máy

Check `ac_testable` (stage "Tìm hiểu", workflow "Code (đầy đủ)") trượt khi một AC có từ không đo được.

## A. Chạy bằng lệnh (CLI)

Điều kiện đầu: đã `uv sync`, đứng ở thư mục gốc repo.

Bước: chạy

```
uv run python -c "from mimions.services.checks import vague_terms as v; print(v('Then trang hiện nhanh'), v('Then nút \"Sửa nhanh\" bị ẩn'), v('Then ghi log vào nhánh chính'), v('Then hiện A, B v.v.'), v('gửi nếu\ncó thể'), v('Then hiện trong vòng 2 giây'))"
```

Kết quả mong đợi và kết quả chạy thật (2026-12-15):

| Văn bản | Mong đợi | Thực tế |
|---|---|---|
| `Then trang hiện nhanh` | `['nhanh']` | `['nhanh']` |
| `Then nút "Sửa nhanh" bị ẩn` (trong nháy) | `[]` | `[]` |
| `Then hệ thống ghi log vào nhánh chính` | `[]` (không khớp nhầm "nhánh") | `[]` |
| `Then hiện A, B v.v.` | `['v.v.']` | `['v.v.']` |
| `gửi nếu⏎có thể` (xuống dòng giữa cụm) | `['nếu có thể']` | `['nếu có thể']` |
| `Then hiện trong vòng 2 giây` | `[]` | `[]` |

Test tự động: `uv run pytest -q -p no:cacheprovider tests/test_quality.py tests/test_prompt_pack.py -k self2`.

## B. Trên giao diện (UI)

Điều kiện đầu: Mimions chạy, có project và team, AI đã viết xong `requirements` của một ticket workflow "Code (đầy đủ)".

1. Mở ticket, tab Tài liệu, sửa `requirements`: thêm "hệ thống phản hồi nhanh" vào phần Then của một AC. Lưu.
2. Ở thẻ check của stage "Tìm hiểu", bấm chạy lại check.
   - Mong đợi: dòng `ac_testable` đỏ, câu `AC có từ mơ hồ, hãy thay bằng số đo hoặc kết quả quan sát được: AC-n ("nhanh")`.
3. Sửa "nhanh" thành "trong 2 giây", lưu, chạy lại check.
   - Mong đợi: `ac_testable` xanh, summary dạng "N AC đều kiểm thử được".
4. Đổi thành `nút "Sửa nhanh" bị ẩn` (từ trong nháy), chạy lại.
   - Mong đợi: vẫn xanh.
5. Thêm "v.v." vào dòng "Cách kiểm:" của một AC `[review]`, chạy lại.
   - Mong đợi: đỏ, nêu AC đó và "v.v.".
6. Mở prompt stage "Tìm hiểu" (log của lượt AI).
   - Mong đợi: có gạch đầu dòng "Do not use words that cannot be measured in an AC …".

Ghi chú: các bước UI (B) chưa chạy trong môi trường build (không có UI); người kiểm tay chạy ở gate.
