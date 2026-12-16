# Check `tests_catch_change` — phần đã làm và phần để lại (SELF-9)

Đã làm: một mutant "bỏ toàn bộ code vừa sửa (không phải test), giữ test", chạy lệnh `test` của profile một lần, luôn trả cây về HEAD.

Chưa làm (ý tiếp theo, từ bản nghiên cứu):
- Mutant theo từng dòng đổi (đảo `==`/`!=`, `<`/`<=`, bỏ một lệnh gọi) trên dòng có coverage, báo mutant sống sót cho AI.
- Reviewer LLM đề xuất mutant và lọc mutant tương đương (ACH, arXiv 2501.12862).
- Chạy `mutmut` khi profile của repo đích khai báo nó, chỉ trên file đổi.
- Tách hai commit "test đỏ" rồi "code" và kiểm thứ tự (vòng TDD của Cursor).
- Chạy trên cây chưa commit (hiện `skipped`), và trên bản sao tạm để không đụng cây thật.
