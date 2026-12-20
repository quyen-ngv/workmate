# Chạy AI bằng model của nhà cung cấp khác (OpenAI-compatible)

Ngoài Claude và Kiro, Minions chạy được mọi model có API **Chat Completions** kiểu OpenAI và hỗ trợ tool calling: OpenAI, OpenRouter, Google Gemini, DeepSeek, Qwen (DashScope), Mistral, Groq, Together, xAI, và LLM chạy trên máy (Ollama, LM Studio, vLLM, llama.cpp server).

## 0. Cách nhanh: thẻ mẫu và server trên máy (AO-101)

Kết nối › Model AI có sẵn thẻ cho OpenAI, Google Gemini, xAI, Mistral, DeepSeek, Qwen, Kimi, GLM, MiniMax, OpenRouter, Together, Groq, Fireworks, Azure OpenAI và AWS Bedrock (`src/minions/domain/provider_templates.py`). Dán key, kiểm địa chỉ API rồi bấm Thêm: kết nối được tạo với model gợi ý, không phải gõ JSON.

- Giá, context, tool calling lấy từ danh mục models.dev: bản chụp `src/minions/data/models_dev.json`, nút **Cập nhật danh mục** tải lại `https://models.dev/api.json` (timeout 10 s, tối đa 20 MB, kiểm cấu trúc; lỗi thì giữ bản cũ). Bản đã tải nằm ở `<data>/model-catalog.json`, xoá đi là về bản chụp.
- Kết nối lưu id nhà cung cấp trong danh mục ở `catalog`; giá trị khai tay trong `models` luôn thắng danh mục.
- Địa chỉ API chỉ lấy từ thẻ mẫu và do người xác nhận trong ô; dữ liệu tải về không bao giờ đổi địa chỉ.
- Server trên máy: mở trang Kết nối thì office hỏi `127.0.0.1` ở cổng 11434 (Ollama), 1234 (LM Studio), 8000 (vLLM), 8080 (llama.cpp), 1 giây mỗi cổng. Server trả lời và chưa có kết nối thì hiện thẻ "Thêm …" một chạm; Ollama chỉ liệt kê model có `tools` trong `/api/show`.

### Azure OpenAI và AWS Bedrock

| Nhà cung cấp | Địa chỉ API | Key | Ghi chú |
|---|---|---|---|
| Azure OpenAI | `https://<resource>.openai.azure.com/openai/v1` | key của resource, gửi ở header `api-key` (`auth_header: "api-key"`) | Tên model là tên deployment |
| AWS Bedrock | `https://bedrock-runtime.<region>.amazonaws.com/openai/v1` | Bedrock API key, gửi `Authorization: Bearer` | Không dùng access key IAM (SigV4 chưa hỗ trợ) |

### Vertex AI through LiteLLM

Vertex AI cần OAuth của Google, office chưa có. Chạy [LiteLLM proxy](https://docs.litellm.ai/docs/proxy/quick_start) trên máy rồi khai nó như một kết nối tự khai:

```yaml
# litellm.yaml — đăng nhập trước bằng: gcloud auth application-default login
model_list:
  - model_name: gemini-pro
    litellm_params:
      model: vertex_ai/gemini-2.5-pro
      vertex_project: my-project
      vertex_location: us-central1
```

`litellm --config litellm.yaml --port 4000`, rồi thêm kết nối `vertex` với `base_url` `http://localhost:4000/v1` và model `gemini-pro` (`tools: true`). Địa chỉ localhost nên chi phí tính 0 khi không khai giá: khai `input_price`/`output_price` tay nếu muốn thấy chi phí. Chưa chạy thử thật.

## 1. Thêm nhà cung cấp tự khai

Kết nối › Model AI › **Tự khai (OpenAI-compatible)** › Thêm:

| Ô | Ý nghĩa |
|---|---|
| id | Tên ngắn, là tiền tố của model (vd `openrouter`). Không được là `claude` hay tiền tố của một CLI (`kiro`, `codex`, `gemini-cli`, `opencode`, `qwen-code`, `copilot`, `goose`, `kimi-cli`, `mistral-vibe`). |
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
