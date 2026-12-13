import json, os
CFG = os.path.join(os.path.dirname(__file__), "config.json")

def can_call(hour: int) -> bool:
    h = json.load(open(CFG))["calling_hours"]
    return h["start"] <= hour < h["end"]
