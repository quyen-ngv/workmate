# Chạy AI bằng model của nhà cung cấp khác (OpenAI-compatible)

Ngoài Claude và Kiro, Minions chạy được mọi model có API **Chat Completions** kiểu OpenAI và hỗ trợ tool calling: OpenAI, OpenRouter, Google Gemini, DeepSeek, Qwen (DashScope), Mistral, Groq, Together, xAI, và LLM chạy trên máy (Ollama, LM Studio, vLLM, llama.cpp server).

## 1. Thêm nhà cung cấp

Cài đặt › Kết nối › **Nhà cung cấp model (OpenAI-compatible)** › Thêm:

| Ô | Ý nghĩa |
|---|---|
| id | Tên ngắn, là tiền tố của model (vd `openrouter`). Không được là `claude` hay `kiro`. |
| base_url | Địa chỉ API, phần trước `/chat/completions`. |
| api_key (bí mật) | Lưu trong `<data>/secrets/<id>.json`, không hiện lại trên trang, không vào log. Bỏ trống với LLM trên máy. |
| models | JSON: id model → thông tin (bảng dưới). Bấm **Kiểm tra** để tự thêm các model mà `GET /models` trả về; model đã khai tay được giữ nguyên. |

Thông tin của một model (đều tuỳ chọn):

| Khoá | Mặc định | Ý nghĩa |
|---|---|---|
| `input_price`, `output_price` | không có | USD / 1 triệu token vào / ra. Không khai: máy này (localhost) = 0, nơi khác = "không đo được". |
| `context_window` | `context_window` của office | Số token context, để tính độ đầy context của run. |
| `tools` | `true` | Có tool calling. `false`: không chọn được cho ticket (422) và run không bắt đầu. |
| `reasoning` | `false` | Nhận `reasoning_effort`: effort `low`/`medium`/`high` gửi nguyên, `xhigh`/`max` gửi `high`. |
| `vision` | `false` | Chỉ ghi nhận, chưa gửi ảnh. |

## 2. Chọn model

Chuỗi model là `<id kết nối>:<model>`, tách ở dấu `:` đầu tiên: `ollama:qwen2.5-coder:32b` là model `qwen2.5-coder:32b` của kết nối `ollama`. Dùng chuỗi này ở mọi chỗ chọn model đang có: Cài đặt › AI, team, vị trí, nhân viên, ticket và từng bước của ticket. Tiền tố không phải id một nhà cung cấp thì chạy như cũ (Claude); `kiro:` luôn là Kiro.

Trước mỗi run ticket office gọi `GET {base_url}/models`: key bị từ chối (401/403) thì ticket chờ và nhắc sửa key của kết nối; không gọi được thì ticket chờ mạng rồi tự chạy lại.

## 3. Ví dụ cấu hình

**OpenRouter** — model: `openrouter:deepseek/deepseek-chat`
```json
{"base_url": "https://openrouter.ai/api/v1",
 "models": {"deepseek/deepseek-chat": {"input_price": 0.27, "output_price": 1.1, "context_window": 64000}}}
```

**Google Gemini** (endpoint OpenAI-compatible) — model: `gemini:gemini-2.5-flash`
```json
{"base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
 "models": {"gemini-2.5-flash": {"input_price": 0.3, "output_price": 2.5, "context_window": 1000000, "reasoning": true}}}
```

**DeepSeek** — model: `deepseek:deepseek-chat`
```json
{"base_url": "https://api.deepseek.com/v1",
 "models": {"deepseek-chat": {"input_price": 0.27, "output_price": 1.1, "context_window": 64000}}}
```

**Ollama** (trên máy, không key) — model: `ollama:qwen2.5-coder:32b`
```json
{"base_url": "http://localhost:11434/v1",
 "models": {"qwen2.5-coder:32b": {"context_window": 32768}}}
```

**LM Studio** (trên máy, không key; bật Developer › Start Server) — model: `lmstudio:qwen2.5-coder-14b-instruct`
```json
{"base_url": "http://localhost:1234/v1",
 "models": {"qwen2.5-coder-14b-instruct": {"context_window": 32768}}}
```

Giá trong ví dụ là để minh hoạ; lấy giá hiện hành ở trang của nhà cung cấp.

## 4. AI làm việc thế nào với runtime này

- Có 6 tool sửa code cùng tên với Claude: Read, Write, Edit, Bash, Glob, Grep, cùng các tool của office (`mcp__office__…`). Mọi lời gọi đi qua cùng gate và luật quyền như Claude: hỏi/duyệt, luật của team, chỉ ghi file trong thư mục làm việc của ticket.
- Lịch sử hội thoại lưu trong office: run được duyệt xong một tool thì chạy tiếp từ đúng chỗ dừng, kể cả sau khi khởi động lại.
- Token và chi phí lấy từ trường `usage` của câu trả lời. Nhà cung cấp không trả `usage` thì run hiện "không đo được", không hiện 0.
- MCP server ngoài của team chưa dùng được với runtime này: run ghi một dòng và vẫn chạy.
- Model phải hỗ trợ tool calling; với Ollama chọn model có nhãn "tools".
