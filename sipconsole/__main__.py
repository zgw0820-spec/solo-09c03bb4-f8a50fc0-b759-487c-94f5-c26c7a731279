import uvicorn

uvicorn.run("sipconsole.app:app", host="0.0.0.0", port=8000, log_level="info")
