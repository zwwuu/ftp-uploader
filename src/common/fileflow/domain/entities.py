from dataclasses import dataclass

STATES = (
    "STARTING",
    "PROCESSING",
    "STAGED",
    "SUCCESS",
    "FAILED"
)


@dataclass
class TaskRecord:
    id:int
    run_id: str
    job: str
    state: str
    detail: dict
    created_at: str
    updated_at: str

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "run_id": self.run_id,
            "job": self.job,
            "state": self.state,
            "detail": self.detail,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
