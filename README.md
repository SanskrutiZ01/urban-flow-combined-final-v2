# Urban Flow AI Combined

Frontend from Urban Flow + Python YOLO backend from Adaptive Traffic Control.

## Backend

```powershell
cd backend
python -m pip install -r requirements.txt
python -m uvicorn server:app --host 127.0.0.1 --port 8000 --reload
```

Place your traffic video at `backend/video.mp4`.

## Frontend

```powershell
copy .env.example .env
npm install --legacy-peer-deps
npm run dev
```

Open `http://localhost:8080`.

## Login
- `admin@traffic.io / admin123`
- `operator@traffic.io / op123`
