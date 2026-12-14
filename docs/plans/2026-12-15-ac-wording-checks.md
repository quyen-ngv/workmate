# Check từ ngữ trong AC — phần đã làm và phần chưa làm (SELF-2)

Nguồn: bản nghiên cứu của SELF-2 (ISO/IEC/IEEE 29148 và "requirements smells" của Femmer và cộng sự
https://ar5iv.labs.arxiv.org/html/1611.08847 ; GitHub spec-kit `analyze`/`specify`/`checklist`; Kiro feature specs;
EARS https://alistairmavin.com/ears/).

## Đã làm (lát 1)
- `VAGUE_TERMS` và `vague_terms()` trong `src/mimions/services/checks.py`; `check_ac_testable` trượt khi AC (kể cả `[review]`
  và dòng "Cách kiểm:") có từ mơ hồ, nêu AC và từ; `data["vague"]`.
- Dặn trong `STAGE_INSTRUCTIONS["understand"]`.

## Chưa làm
1. Kiểu luật `wording` trong `doccore/model.py` (`RULE_TYPES`) để pack khai danh sách từ cấm cho AC/BR/REQ của flow epic/task; team sửa được trong pack.
2. Danh sách `VAGUE_TERMS` cấu hình theo team / project (hiện cố định trong code).
3. Cú pháp EARS ("When <trigger>, the <system> shall <response>") bên cạnh Given/When/Then.
4. Lượt "Analyze Requirements" kiểu Kiro (mâu thuẫn logic, ràng buộc xung đột) cho flow `code` trước gate requirement.
5. Checklist "unit tests for requirements" theo Completeness / Clarity / Consistency / Measurability / Coverage.
6. Smell khác: đại từ mơ hồ, so sánh, phủ định (nguồn đo precision thấp, báo nhầm nhiều: chỉ làm khi có cách giảm báo nhầm).
7. Check `plan_ac` của workflow `quick` chưa quét từ mơ hồ.
