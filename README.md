# Smart College Enquiry Chatbot (Mini Project)

A mini **AI-style college enquiry chatbot** with:
- **Student / Parent login** (role-based access)
- **Chat UI** (HTML/CSS/JS)
- **Flask backend** (sessions + API)
- **Dynamic data retrieval** from the official GRIET website using `requests` + `BeautifulSoup`

## Features
- Role-based responses (Student vs Parent)
- Lightweight intent detection (keyword-based; easy to upgrade later)
- Live scraping to return official links/snippets for common queries (admissions, fee structure, courses, placements, exams)

## Run locally (Windows)

```powershell
cd C:\Users\User\Documents\smart-college-chatbot
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
$env:FLASK_APP = "app.py"
$env:FLASK_ENV = "development"
python app.py
```

Open `http://127.0.0.1:5000`.

## Demo accounts
- Student: `student1` / `student123`
- Parent: `parent1` / `parent123`

## Notes
- This project scrapes content from the official website: `https://www.griet.ac.in/`
- If the site layout changes, update the keyword/link matching in `app.py`.
