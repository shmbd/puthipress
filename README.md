# পুঁথিপ্রেস · PuthiPress

বাংলা ও ইংরেজি যেকোনো PDF (ডিজিটাল টেক্সট বা স্ক্যান করা বই) থেকে প্রোফেশনাল **EPUB 3** (+ EPUB 2 `toc.ncx`) ই-বুক তৈরির ক্রস-প্ল্যাটফর্ম লোকাল স্টুডিও (Windows, macOS, Linux)।

---

## প্রধান সুবিধাসমূহ

- **হাইব্রিড কনভার্সন ইঞ্জিন (`Smart Auto`)**
  - **ডিজিটাল ইউনিকোড PDF:** কোনো API key ছাড়াই সাথে সাথে অফলাইনে ফন্ট সাইজ, বোল্ড/ইটালিক, শিরোনাম, হেডার-ফুটার বাদ দেওয়া, ফুটনোট ও এমবেডেড ছবি আলাদা করে নেয়।
  - **স্ক্যান করা PDF ও পুরোনো বিজয়/নন-ইউনিকোড PDF:** স্বয়ংক্রিয়ভাবে শনাক্ত করে **Gemini Vision AI** (নিজের API key দিলে — সক্রিয় `gemini-3.5-flash-lite` / `3.6-flash` / `3.8-flash` / `4-hydrogen` / `4-carbon` প্রিসেট, লাইভ **Fetch Models** বাটন, কাস্টম মডেল ID এবং **প্রতি রিকোয়েস্টে ১–৫ পাতা ব্যাচিং**) অথবা **বিল্ট-ইন অফলাইন Tesseract OCR** (`ben` `tessdata_best` + `eng`)-এ রূপান্তর করে।
- **বিল্ট-ইন অফলাইন ফন্ট:** `Noto Serif` ও `Noto Serif Bengali` (মোট ৬টি TTF ফাইল) অ্যাপের ভেতরেই বান্ডেল করা আছে — তাই ইন্টারনেট ছাড়াই তৈরি EPUB-এ যুক্তাক্ষর ও ইংরেজি ইটালিক সুন্দরভাবে দেখাবে।
- **পপ-আপ ফুটনোট ও ক্লিকেবল নির্ঘণ্ট:** EPUB 3 `noteref` / `footnote` পপ-আপ + রিটার্ন লিংক (`↩`), অদৃশ্য মুদ্রিত পৃষ্ঠা অ্যাংকর (`page-list`), এবং নির্ঘণ্ট/Index-এর পৃষ্ঠা নম্বরে অটো হাইপারলিংক।
- **কভার অটো-ক্রপ ও রিপ্লেস:** প্রথম পৃষ্ঠার বাড়তি সাদা স্ক্যান মার্জিন নিজে থেকেই ছেঁটে দেয়; চাইলে নিজের কভার ছবিও আপলোড করা যাবে।
- **বিরতি ও রিজিউম (Resumable Cache):** প্রতিটি পৃষ্ঠার Markdown আলাদা ফাইলে সেভ থাকে — বড় বই কনভার্টের সময় Pause করলে বা নেটওয়ার্ক বন্ধ হলে পরে **যেখান থেকে থেমেছিল সেখান থেকেই** আবার চলবে।
- **বিল্ট-ইন রিডার ও পাশাপাশি প্রুফরিডার:** কনভার্ট শেষেই Paper / Sepia / Night থিমে অধ্যায় প্রিভিউ দেখা যায়, আর যেকোনো পৃষ্ঠার **মূল স্ক্যান ছবির পাশে বসে Markdown এডিট** করে এক ক্লিকেই **EPUB রিবিল্ড** করা যায়।
- **ডুয়াল ক্রস-চেক (ঐচ্ছিক):** Gemini Vision দিয়ে পড়ার সময় অফলাইন Tesseract দিয়ে মিলিয়ে বাদ পড়া লাইনের সম্ভাব্য পাতাগুলো `⚑` দিয়ে চিহ্নিত করা যায়।
- **প্রাইভেসি:** সব কাজ লোকালি `127.0.0.1`-এ চলে; Gemini API key সার্ভারে কোনো ফাইলে লেখা হয় না।

---

## সরাসরি ডাউনলোড ও ইনস্টল (Python বা Tesseract আলাদা করে লাগবে না)

**[GitHub Releases](https://github.com/shmbd/puthipress/releases/latest)** থেকে আপনার অপারেটিং সিস্টেম অনুযায়ী ফাইল নামিয়ে নিন (`v1.0.1+` থেকে অফলাইন **Tesseract + বাংলা `tessdata_best` + ইংরেজি** প্যাকেজের ভেতরেই বান্ডেল করা আছে):

- **Windows (সবচেয়ে সহজ):** `PuthiPress-*-Windows-Setup.exe` ডাউনলোড করে ডাবল-ক্লিক করে ইনস্টল করুন (Start Menu ও ঐচ্ছিক Desktop শর্টকাটসহ)।
  *(ইনস্টল ছাড়া চালাতে চাইলে `PuthiPress-*-Windows-Portable.zip` আনজিপ করে `PuthiPress.exe` খুলুন। প্রথমবার চালানোর সময় পেইড কোড-সাইনিং সার্টিফিকেট না থাকায় Windows SmartScreen পপ-আপ এলে **More info → Run anyway** চাপুন।)*
- **Linux (x86_64):** `PuthiPress-*-Linux-x86_64.tar.gz` আনপ্যাক করে `./PuthiPress` চালান। অ্যাপ্লিকেশন মেনুতে আইকন যোগ করতে ভেতরের `./install-desktop-entry.sh` রান করুন।

তৈরি হওয়া EPUB ডাউনলোডের পাশাপাশি লোকালি সেভ থাকে:
- **Windows:** `%LOCALAPPDATA%\PuthiPress\output`
- **Linux:** `~/.local/share/puthipress/output`

---

## সোর্স থেকে চালানোর নিয়ম (macOS / ডেভেলপার)

**প্রয়োজন:** কম্পিউটারে **Python 3.10 বা তার নতুন সংস্করণ** (https://www.python.org/downloads/ — Windows-এ ইনস্টলের সময় **"Add python.exe to PATH"** টিক দিতে ভুলবেন না)। প্রথমবার চালানোর সময় মাত্র একবার ইন্টারনেট লাগবে ৫টি ছোট প্যাকেজ ইনস্টল করতে।

- **Windows:** `start_windows.bat` ফাইলে ডাবল-ক্লিক করুন।
- **macOS:** প্রথমবার টার্মিনালে `chmod +x start_mac.command` চালিয়ে তারপর `start_mac.command`-এ ডাবল-ক্লিক করুন।
- **Linux:** `./start_linux.sh` চালান (দরকার হলে আগে `chmod +x start_linux.sh`)।

চালু হলে নিজে থেকেই আপনার ব্রাউজারে `http://127.0.0.1:8765` খুলে যাবে। তৈরি হওয়া EPUB ডাউনলোড বাটনের পাশাপাশি `data/output/` ফোল্ডারেও সংরক্ষিত থাকে।

---

## অফলাইন OCR (Tesseract) ইনস্টল — শুধু সোর্স / macOS ব্যবহারকারীদের জন্য

> **Windows ও Linux রিলিজ প্যাকেজে** Tesseract ও `ben`/`eng` ডাটা আগে থেকেই বান্ডেল করা আছে — আলাদা করে ইনস্টল করতে হবে না।

সোর্স কোড থেকে চালালে অথবা macOS-এ সম্পূর্ণ অফলাইন OCR চাইলে ইনস্টল করুন:

- **Windows:**
  ```powershell
  winget install UB-Mannheim.TesseractOCR
  ```
  *(ইনস্টলার চলার সময় **Additional language data → Bengali** অপশনটি সিলেক্ট করুন।)*
- **macOS:**
  ```bash
  brew install tesseract tesseract-lang
  ```
- **Ubuntu / Debian:**
  ```bash
  sudo apt install tesseract-ocr tesseract-ocr-ben tesseract-ocr-eng
  ```

*(ঐচ্ছিক)* কঠোর EPUB 3.2 ভ্যালিডেশনের জন্য সিস্টেমে `epubcheck` থাকলে PuthiPress স্বয়ংক্রিয়ভাবে তা চালিয়ে ফলাফল দেখায়; না থাকলেও বিল্ট-ইন XML ভ্যালিডেটর সবসময় চালু থাকে।

---

## কমান্ড-লাইন ব্যবহার (CLI)

একসাথে ব্যাচ বা টার্মিনাল থেকে কনভার্ট করতে:

```bash
# ডিজিটাল টেক্সট PDF (অফলাইন)
python cli.py book.pdf -o book.epub

# স্ক্যান করা বাংলা PDF (Gemini Vision AI — ৩ পাতা করে ব্যাচ)
python cli.py scanned_bn.pdf -o book.epub --mode gemini --lang bn --gemini-key "YOUR_KEY" --model gemini-3.5-flash-lite --batch-size 3 --thinking minimal --pages "1-20"

# স্ক্যান করা PDF (সম্পূর্ণ অফলাইন Tesseract)
python cli.py scanned.pdf -o book.epub --mode tesseract --lang bn+en
```

---

## স্ট্যান্ডঅ্যালোন বাইনারি (.exe / macOS / Linux) বিল্ড (ঐচ্ছিক)

যে OS-এর জন্য বাইনারি চান সেই OS-এ চালান:

```bash
pip install pyinstaller
python build_desktop_exe.py
```

আউটপুট তৈরি হবে `dist/PuthiPress/` ফোল্ডারে। রিপোজিটরিতে `.github/workflows/build.yml`-ও যুক্ত করা আছে, যাতে GitHub Actions থেকেও এক ক্লিকে Windows/macOS/Linux বান্ডেল তৈরি করা যায়।
