import json
import logging
import math
import os
import re
import threading
from collections import defaultdict
import requests
from django.conf import settings
from django.core.cache import cache
from google import genai
from google.genai import types
from google.genai.errors import APIError
from huggingface_hub import InferenceClient
from huggingface_hub.errors import HfHubHTTPError, InferenceTimeoutError
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import UserRateThrottle
from rest_framework.views import APIView
from .runner import run_and_trace
from .serializers import ChatbotSerializer, HanSer, VisSer,CFCoachMessageSerializer,CFCoachSerializer
from groq import Groq
from groq import APITimeoutError, APIError as GroqAPIError, Groq, RateLimitError as GroqRateLimitError

class AIThrottle(UserRateThrottle):
    scope = "ai"
    rate = "4/min"

class CFThrottle(UserRateThrottle):
    scope = "cf"
    rate = "30/min"

class Hello(APIView):
    def get(self, request):
        return Response("done")

logger = logging.getLogger(__name__)

_RUN_SLOTS = threading.BoundedSemaphore(4)


class Visual(APIView):
    throttle_classes = [CFThrottle]

    def post(self, request):
        serializer = VisSer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        data = serializer.validated_data

        if not _RUN_SLOTS.acquire(timeout=5):
            return Response({"success": False, "error": "Visualizer is busy, try again in a moment."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            result = run_and_trace(data.get("code", ""), data.get("input", ""))
        except Exception:
            logger.exception("Visualizer crashed")
            result = {"status": "internal_error", "message": "Visualizer failed to run this program."}
        finally:
            _RUN_SLOTS.release()

        if result["status"] == "internal_error":
            return Response({"success": False, "error": result["message"]},
                            status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response({"success": True, **result}, status=status.HTTP_200_OK)

client1 = InferenceClient(
    model=os.getenv("COMPLEXITY_MODEL_ID"),
    token=os.getenv("huggingface_token"),
    timeout=30,
)

SYSTEM_PROMPT1 = (
    "You are a Python algorithmic complexity analyzer. "
    "Analyze the user's Python code considering built-in data structures "
    "(list, set, dict, deque, heapq, bisect) and recursion. "
    "Respond ONLY with raw valid JSON containing exactly three keys: "
    '"time_complexity", "space_complexity", and "explanation".'
)

class FTC(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes = [AIThrottle]
    def post(self, request):
        raw_code = request.data.get("code", "")
        if not isinstance(raw_code, str) or not raw_code.strip():
            return Response(
                {"error": "Code is required to analyze complexity"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        code = raw_code.strip()
        if len(code) > 15000:
            return Response(
                {"error": "Code is too big"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            response = client1.chat.completions.create(
                messages=[{"role": "system", "content": SYSTEM_PROMPT1},{"role": "user", "content": code},],max_tokens=300)
        except InferenceTimeoutError:
            return Response(
                {"error": "Hugging Face timed out"},status=status.HTTP_504_GATEWAY_TIMEOUT)
        except HfHubHTTPError as exc:
            return Response(
                {"error": "Hugging Face failed", "detail": str(exc)},status=status.HTTP_502_BAD_GATEWAY)

        raw = response.choices[0].message.content.strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        try:
            result = json.loads(match.group(0) if match else raw)
            return Response(result, status=status.HTTP_200_OK)
        except json.JSONDecodeError:
            return Response({"raw_reply": raw}, status=status.HTTP_200_OK)

client2=genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
SYSTEM_PROMPT2 = (
    "Be polite and humble. Your name is Jarvis.\n"
    "Only ans coding related doubts, or basic doubts like your name, you can see code etc and greetings. "
    "If msg is not related to these topics politely tell them you are a code helper.\n"
    "If user pastes code, answer with respect to it; default code is right below."
)


class CB(APIView):
    throttle_classes = [AIThrottle]
    permission_classes = [IsAuthenticated]
    def post(self, request):
        serializer = ChatbotSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        v = serializer.validated_data
        history_str = "\n".join(f"{m['sender']}: {m['content']}" for m in v.get("history", [])[-5:])
        user_content = (f"Context Code:\n{v.get('code', '')}\n\n"f"Recent History:\n{history_str}\n\n"f"User says: {v.get('currentMsg', '')}")

        try:
            response = client2.models.generate_content(model="gemini-2.5-flash",contents=user_content,config=types.GenerateContentConfig(system_instruction=SYSTEM_PROMPT2,),)
        except APIError as exc:
            return Response({"error": "Gemini Failed", "response": str(exc)},status=status.HTTP_500_INTERNAL_SERVER_ERROR,)

        if not response.text:
            return Response({"error": "Gemini Failed", "response": "Something went wrong"},status=status.HTTP_500_INTERNAL_SERVER_ERROR,)

        return Response({"reply": response.text}, status=status.HTTP_200_OK)
        
class Han(APIView):
    throttle_classes = [CFThrottle]
    permission_classes = [IsAuthenticated]
    def get(self, request):
        serializer = HanSer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        userId = serializer.validated_data["userId"].strip().lower()
        cache_key = f"cf:profile:{userId}"
        cached_data = cache.get(cache_key)
        if cached_data is not None:
            return Response(cached_data, status=status.HTTP_200_OK)
        try:
            response = requests.get(f"{settings.CODEFORCES_USER_INFO}?handles={userId}",timeout=5,)
            data = response.json()
        except (requests.exceptions.RequestException, ValueError):
            return Response({"error": "Failed to connect to Codeforces"},status=status.HTTP_502_BAD_GATEWAY,)
        if response.status_code == 200 and data.get("status") == "OK":
            cache.set(cache_key, data, 1000)
        return Response(data, status=response.status_code)

VERDICT_MAP = {
    "OK": "OK",
    "WRONG_ANSWER": "WRONG_ANSWER",
    "TIME_LIMIT_EXCEEDED": "TLE",
    "MEMORY_LIMIT_EXCEEDED": "MLE",
}

def clean_submissions(submissions):
    def problem_template():
        return {
            "rating": None,
            "tags": [],
            "accepted": False,
            "counts": defaultdict(int)
        }

    problems = defaultdict(problem_template)

    for sub in submissions:
        p = sub["problem"]
        key = f"{p.get('contestId','gym')}-{p['index']}"
        if problems[key]["rating"] is None:
            problems[key]["rating"] = p.get("rating")
            problems[key]["tags"] = p.get("tags", [])

        verdict = sub.get("verdict","OTHER")
        normalized = VERDICT_MAP.get(verdict, "OTHER")
        problems[key]["counts"][normalized] += 1
        if verdict == "OK":
            problems[key]["accepted"] = True

    final_output = {}
    for k, v in problems.items():
        v["counts"] = dict(v["counts"])
        final_output[k] = v

    return final_output



def derive_stats(cleaned_data):
    rating_count = defaultdict(int)
    verdict_count = defaultdict(int)
    tag_stats = defaultdict(lambda: {
        "attempted": 0,
        "solved": 0,
        "submissions": 0
    })

    for problem in cleaned_data.values():
        rating = problem["rating"]
        tags = problem["tags"]
        counts = problem["counts"]
        accepted = problem["accepted"]
        total_submissions = sum(counts.values())
        if accepted and rating is not None:
            rating_count[str(rating)] += 1
        for verdict, cnt in counts.items():
            verdict_count[verdict] += cnt
        for tag in tags:
            tag_stats[tag]["attempted"] += 1
            tag_stats[tag]["submissions"] += total_submissions
            if accepted:
                tag_stats[tag]["solved"] += 1

    return {
        "rating_bucket": dict(rating_count),
        "verdicts": dict(verdict_count),
        "tag_stats": dict(tag_stats)
    }

class Subinfo(APIView):
    throttle_classes = [CFThrottle]
    permission_classes=[IsAuthenticated]
    def get(self, request):
        serializer = HanSer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        userId = serializer.validated_data["userId"].strip().lower()
        cache_key=f"cf:submissions:{userId}"
        cache_data=cache.get(cache_key)
        if cache_data is not None:
            return Response(cache_data,status=status.HTTP_200_OK)
        try:
            response = requests.get(f"{settings.CODEFORCES_USER_STATUS}?handle={userId}",timeout=10)
            response.raise_for_status()
            data = response.json()
            if data["status"] != "OK":
                return Response({"error": "Codeforces API returned error"},status=status.HTTP_502_BAD_GATEWAY)
            cleaned_data = clean_submissions(data["result"])
            derived_data=derive_stats(cleaned_data)
            cache.set(cache_key,derived_data,600)
            return Response(derived_data, status=status.HTTP_200_OK)
        except requests.exceptions.RequestException:
            return Response({"error": "Failed to connect to Codeforces"},status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        

def compute_iqr(ranks):
    sorted_ranks = sorted(ranks)
    n = len(sorted_ranks)
    q1 = sorted_ranks[n // 4]
    q3 = sorted_ranks[(3 * n) // 4]
    return q3 - q1

def recent(ranks, deltas):
    k = min(5, len(ranks))
    if k == 0:
        return None
    recent_ranks = ranks[-k:]
    recent_deltas = deltas[-k:]
    total = k
    best_rank = min(recent_ranks)
    worst_rank = max(recent_ranks)
    avg_rank = sum(recent_ranks) // total
    avg_delta = sum(recent_deltas) / total
    iqr = compute_iqr(recent_ranks)
    iqr_ratio = round(iqr / avg_rank, 3) if avg_rank > 0 else 0
    positive_cnt = sum(1 for d in recent_deltas if d > 0)
    positive_ratio = round((positive_cnt / total) * 100, 1)
    longest_streak = 0
    current = 0
    for d in recent_deltas:
        if d > 0:
            current += 1
            longest_streak = max(longest_streak, current)
        else:
            current = 0

    mean_rank = sum(recent_ranks) / total
    variance = sum((r - mean_rank) ** 2 for r in recent_ranks) / total
    rank_std_dev = int(math.sqrt(variance))

    return {
        "window": f"last_{k}",
        "total_contests": k,
        "best_rank": best_rank,
        "worst_rank": worst_rank,
        "avg_rank": avg_rank,
        "avg_delta": round(avg_delta, 1),
        "positive_ratio": positive_ratio,
        "longest_streak": longest_streak,
        "rank_stability": rank_std_dev,
        "iqr_ratio": iqr_ratio
    }

def derive_contest_analytics(contests):
    if not contests:
        return []
    graph_data = []
    total = len(contests)
    ranks = []
    deltas = []
    for c in contests:
        ranks.append(c["rank"])
        deltas.append(c["newRating"] - c["oldRating"])
        graph_data.append({
            "contestName": c.get("contestName", ""),
            "time": c["ratingUpdateTimeSeconds"],
            "rating": c["newRating"],
            "delta": deltas[-1],
            "rank": c["rank"],
        })

    best_rank = min(ranks)
    worst_rank = max(ranks)
    avg_rank = sum(ranks) // total
    avg_delta = sum(deltas) / total
    iqr = compute_iqr(ranks)
    iqr_ratio = round(iqr / avg_rank, 3) if avg_rank > 0 else 0
    positive_cnt = sum(1 for d in deltas if d > 0)
    positive_ratio = round((positive_cnt / total) * 100, 1)
    longest_streak = 0
    current = 0
    for d in deltas:
        if d > 0:
            current += 1
            longest_streak = max(longest_streak, current)
        else:
            current = 0

    mean_rank = sum(ranks) / total
    variance = sum((r - mean_rank) ** 2 for r in ranks) / total
    rank_std_dev = int(math.sqrt(variance))
    lifetime = {
        "window": "lifetime",
        "total_contests": total,
        "best_rank": best_rank,
        "worst_rank": worst_rank,
        "avg_rank": avg_rank,
        "avg_delta": round(avg_delta, 1),
        "positive_ratio": positive_ratio,
        "longest_streak": longest_streak,
        "rank_stability": rank_std_dev,
        "iqr_ratio": iqr_ratio,
        "graphData": graph_data
    }
    recent_stats = recent(ranks, deltas)
    return [lifetime, recent_stats]


class Contestinfo(APIView):
    throttle_classes = [CFThrottle]
    permission_classes=[IsAuthenticated]
    def get(self,request):
        serializer=HanSer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        userId = serializer.validated_data["userId"].strip().lower()
        cache_key=f"cf:contests:{userId}"
        cache_data=cache.get(cache_key)
        if cache_data is not None:
            return Response(cache_data,status=status.HTTP_200_OK)
        try:
            response = requests.get(f"{settings.CODEFORCES_USER_RATING}?handle={userId}",timeout=5)
            response.raise_for_status()
            data = response.json()
            if data["status"] != "OK":
                return Response({"error": "Codeforces API returned error"},status=status.HTTP_502_BAD_GATEWAY)
            derived_data=derive_contest_analytics(data["result"])
            cache.set(cache_key,derived_data,20000)
            return Response(derived_data, status=status.HTTP_200_OK)
        except requests.exceptions.RequestException:
            return Response({"error": "Failed to connect to Codeforces"},status=status.HTTP_500_INTERNAL_SERVER_ERROR)

client3 = Groq(api_key=os.environ.get("GROQ_API_KEY"),timeout=20.0,)

CF_COACH_PROMPT = (
    "You are a concise, data-driven Codeforces coach. "
    "Use ONLY the provided profile, submission stats, and contest analytics JSON to answer. "
    "Cite specific numbers (ratings, tag solve rates, recent rank trends). "
    "Do not invent contest results or ratings that are not in the data."
)

class CFError(Exception):
    def __init__(self, message, http_status=status.HTTP_502_BAD_GATEWAY):
        super().__init__(message)
        self.message = message
        self.http_status = http_status


def _cf_get(url, params, timeout):
    try:
        resp = requests.get(url, params=params, timeout=timeout)
        data = resp.json()
    except (requests.exceptions.RequestException, ValueError):
        raise CFError("Failed to connect to Codeforces")
    if data.get("status") != "OK":
        raise CFError(data.get("comment", "Codeforces API returned error"),
                      status.HTTP_404_NOT_FOUND if resp.status_code == 400 else status.HTTP_502_BAD_GATEWAY)
    return data


def get_cf_profile(handle):
    key = f"cf:profile:{handle}"
    data = cache.get(key)
    if data is None:
        data = _cf_get(settings.CODEFORCES_USER_INFO, {"handles": handle}, 5)
        cache.set(key, data, 1000)
    return data


def get_cf_submission_stats(handle):
    key = f"cf:submissions:{handle}"
    data = cache.get(key)
    if data is None:
        raw = _cf_get(settings.CODEFORCES_USER_STATUS, {"handle": handle}, 10)
        data = derive_stats(clean_submissions(raw["result"]))
        cache.set(key, data, 600)
    return data


def get_cf_contest_stats(handle):
    key = f"cf:contests:{handle}"
    data = cache.get(key)
    if data is None:
        raw = _cf_get(settings.CODEFORCES_USER_RATING, {"handle": handle}, 5)
        data = derive_contest_analytics(raw["result"])
        cache.set(key, data, 20000)
    return data


def build_coach_context(profile, sub_stats, contest_stats):
    user = profile["result"][0]
    prof = {k: user.get(k) for k in ("handle", "rating", "maxRating", "rank", "maxRank")}
    tags = []
    for tag, s in sub_stats.get("tag_stats", {}).items():
        rate = round(s["solved"] / s["attempted"] * 100, 1) if s["attempted"] else 0
        tags.append({"tag": tag, **s, "solve_rate_pct": rate})
    tags.sort(key=lambda t: t["attempted"], reverse=True)
    weakest = sorted((t for t in tags if t["attempted"] >= 5),
                     key=lambda t: t["solve_rate_pct"])[:5]

    lifetime, recent_stats, last_contests = None, None, []
    if contest_stats:
        lifetime = {k: v for k, v in contest_stats[0].items() if k != "graphData"}
        recent_stats = contest_stats[1] if len(contest_stats) > 1 else None
        last_contests = [
            {"name": g["contestName"], "rank": g["rank"], "delta": g["delta"], "rating": g["rating"]}
            for g in contest_stats[0]["graphData"][-10:]
        ]

    return {
        "profile": prof,
        "solved_by_rating": sub_stats.get("rating_bucket", {}),
        "verdicts": sub_stats.get("verdicts", {}),
        "top_tags": tags[:15],
        "weakest_tags_min5_attempts": weakest,
        "contests_lifetime": lifetime,
        "contests_recent": recent_stats,
        "last_10_contests": last_contests,
    }


class CFCoach(APIView):
    throttle_classes = [AIThrottle]
    permission_classes = [IsAuthenticated]
    def post(self, request):
        serializer = CFCoachSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        v = serializer.validated_data
        handle = v["userId"].strip().lower()

        try:
            context = build_coach_context(
                get_cf_profile(handle),
                get_cf_submission_stats(handle),
                get_cf_contest_stats(handle),
            )
        except CFError as exc:
            return Response({"error": exc.message}, status=exc.http_status)

        messages = [
            {"role": "system", "content": CF_COACH_PROMPT},
            {"role": "system", "content": "USER DATA (JSON):\n" + json.dumps(context, separators=(",", ":"))},
        ]
        for m in v.get("history", [])[-6:]:
            messages.append({"role": "assistant" if m["sender"] == "bot" else "user",
                             "content": m["content"]})
        messages.append({"role": "user", "content": v["message"]})

        try:
            completion = client3.chat.completions.create(
                model="llama-3.3-70b-versatile",
                messages=messages,
                temperature=0.4,
                max_tokens=600,
            )
        except GroqRateLimitError:
            return Response({"error": "Coach is busy, try again shortly."},
                            status=status.HTTP_429_TOO_MANY_REQUESTS)
        except APITimeoutError:
            return Response({"error": "Coach timed out"}, status=status.HTTP_504_GATEWAY_TIMEOUT)
        except GroqAPIError as exc:
            logger.exception("Groq failed")
            return Response({"error": "Coach failed", "detail": str(exc)},
                            status=status.HTTP_502_BAD_GATEWAY)

        reply = (completion.choices[0].message.content or "").strip()
        if not reply:
            return Response({"error": "Coach returned an empty reply"},
                            status=status.HTTP_502_BAD_GATEWAY)
        return Response({"reply": reply}, status=status.HTTP_200_OK)

