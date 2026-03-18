# Backend setup

1. Put your traffic video at `backend/video.mp4`.
2. Install Python deps:
   `pip install -r requirements.txt`
3. Start the API:
   `python -m uvicorn server:app --host 127.0.0.1 --port 8000 --reload`

The backend will auto-download `yolov8n.pt` on first run if you do not already have a valid local weights file.
