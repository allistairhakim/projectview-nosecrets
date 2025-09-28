from flask import Flask, jsonify

app = Flask(__name__)

@app.get("/")
def home():
    return """
    <!doctype html>
    <html lang="en">
      <head>
        <meta charset="utf-8"/>
        <meta name="viewport" content="width=device-width, initial-scale=1"/>
        <title>Sample Test Website</title>
        <style>
          body{font-family:system-ui,-apple-system,Segoe UI,Roboto,Ubuntu,Cantarell,Arial,sans-serif;margin:0;background:#0b1020;color:#e8eaf2}
          .wrap{max-width:800px;margin:64px auto;padding:24px}
          .card{background:#121938;border:1px solid #1d2752;border-radius:16px;padding:24px;box-shadow:0 6px 18px rgba(0,0,0,.25)}
          h1{margin:0 0 12px}
          code{background:#0b1020;border:1px solid #1d2752;border-radius:6px;padding:2px 6px}
          a{color:#9ad1ff}
        </style>
      </head>
      <body>
        <div class="wrap">
          <div class="card">
            <h1>✅ Your sample test website is running</h1>
            <p>Edit <code>app.py</code> to customize this page.</p>
            <p>Health endpoint: <a href="/health">/health</a></p>
          </div>
        </div>
      </body>
    </html>
    """

@app.get("/health")
def health():
    return jsonify(status="ok"), 200

if __name__ == "__main__":
    # Dev-only: in Docker we’ll run with gunicorn
    app.run(host="0.0.0.0", port=8000)
