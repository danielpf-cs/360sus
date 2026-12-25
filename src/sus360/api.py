"""Minimal public API scaffold. Candidate files are deliberately inaccessible."""
from uuid import uuid4
from fastapi import FastAPI
from fastapi.responses import JSONResponse

app = FastAPI(title="360SUS", version="0.1.0")

@app.get("/health/ready")
def readiness():
    return JSONResponse(
        status_code=503,
        media_type="application/problem+json",
        content={"type":"urn:360sus:problem:no-approved-release", "title":"No approved release",
                 "status":503,"code":"NO_APPROVED_RELEASE","detail":"No public release exists yet.",
                 "request_id":str(uuid4()),"retryable":False},
    )

@app.get("/v1/releases")
def releases():
    return {"current_release_id":None,"data":[],"page":{"next_cursor":None,"limit":50}}
