from __future__ import annotations

import os
from typing import Iterable

from api.models.resume import JobDescription, MatchResult, NormalizedProfile


def _cosine(a, b) -> float:
    denom = (float((a * a).sum()) ** 0.5) * (float((b * b).sum()) ** 0.5)
    if denom == 0:
        return 0.0
    return float((a @ b) / denom)


class MatchingAgent:
    def __init__(self):
        self.google_key = os.getenv("GOOGLE_API_KEY")
        if self.google_key:
            self.model = None
            try:
                import google.generativeai as genai
                genai.configure(api_key=self.google_key)
                self.gemini_client = genai
            except (ImportError, Exception):
                self.gemini_client = None
        else:
            self.gemini_client = None
            model_name = os.getenv("MATCH_MODEL", "sentence-transformers/all-MiniLM-L6-v2")
            try:
                from sentence_transformers import SentenceTransformer
                self.model = SentenceTransformer(model_name)
            except (ImportError, Exception):
                self.model = None
        self.threshold = float(os.getenv("MATCH_THRESHOLD", "0.65"))
        self.learning_map = {
            "Kubernetes": "Learn Kubernetes basics, then deploy a microservice on EKS/GKE.",
            "System Design": "Practice HLD + LLD with scalability case studies.",
            "SQL": "Complete advanced SQL joins, window functions, and indexing labs.",
        }

    async def _extract_requirements(self, description: str) -> dict[str, list[str]]:
        """Extract required and nice-to-have skills from raw JD text."""
        if not self.google_key or not self.gemini_client:
            # Simple fallback: extract capitalized words as potential skills
            import re
            words = list(set(re.findall(r'\b[A-Z][a-zA-Z0-9+#\.]+\b', description)))
            return {"required": words[:10], "nice": []}

        try:
            model = self.gemini_client.GenerativeModel('gemini-1.5-flash')
            prompt = f"""
            Analyze the following Job Description and extract technical skills.
            Return a JSON object with:
            - "required_skills": List of must-have tech skills
            - "nice_to_have_skills": List of preferred tech skills
            - "min_years_experience": Number (float)
            
            JD: {description[:3000]}
            """
            response = await model.generate_content_async(prompt)
            import json
            import re
            match = re.search(r'\{.*\}', response.text, re.DOTALL)
            if match:
                data = json.loads(match.group(0))
                return {
                    "required": data.get("required_skills", []),
                    "nice": data.get("nice_to_have_skills", []),
                    "min_years": float(data.get("min_years_experience", 0))
                }
        except Exception:
            pass
        return {"required": [], "nice": [], "min_years": 0.0}

    def _best_similarity(self, source: str, targets: Iterable[str]) -> float:
        t = [x for x in targets if x]
        if not t:
            return 0.0
            
        # Cloud-based similarity (Gemini)
        if self.google_key and self.gemini_client:
            try:
                # Batch embed all at once
                items = [source] + t
                result = self.gemini_client.embed_content(
                    model="models/text-embedding-004",
                    content=items,
                    task_type="similarity"
                )
                embeds = result['embeddings']
                import numpy as np
                src = np.array(embeds[0])
                others = [np.array(e) for e in embeds[1:]]
                return max(_cosine(src, e) for e in others)
            except Exception as e:
                # Fallback to token overlap if API fails
                pass
        
        # Local model similarity
        if self.model is not None:
            embeds = self.model.encode([source] + t)
            src = embeds[0]
            return max(_cosine(src, e) for e in embeds[1:])
            
        # Token overlap fallback
        src_tokens = set(source.lower().split())
        score = 0.0
        for item in t:
            tgt_tokens = set(item.lower().split())
            overlap = len(src_tokens & tgt_tokens)
            union = len(src_tokens | tgt_tokens) or 1
            score = max(score, overlap / union)
        return score

    async def match(self, candidate: NormalizedProfile, job: JobDescription) -> MatchResult:
        # 1. Check if we need to extract requirements
        req = list(dict.fromkeys(job.required_skills))
        nice = list(dict.fromkeys(job.nice_to_have_skills))
        min_years = job.min_years_experience
        
        if not req and job.description:
            extracted = await self._extract_requirements(job.description)
            req = extracted.get("required", [])
            nice = extracted.get("nice", [])
            min_years = extracted.get("min_years", 0.0)

        cand_skills = [s.skill.canonical for s in candidate.normalized_skills] + candidate.implied_skills
        req = list(dict.fromkeys(req))
        nice = list(dict.fromkeys(nice))

        req_scores = [self._best_similarity(r, cand_skills) for r in req] if req else [0.0]
        nice_scores = [self._best_similarity(n, cand_skills) for n in nice] if nice else [0.0]

        req_score = sum(req_scores) / max(len(req_scores), 1)
        nice_score = sum(nice_scores) / max(len(nice_scores), 1)

        total_years = max((w.skill.confidence for w in candidate.normalized_skills), default=0.0) * 10
        exp_depth = min(total_years / max(min_years, 1.0), 1.0)

        final = 0.6 * req_score + 0.2 * nice_score + 0.2 * exp_depth
        matched = [r for r, s in zip(req, req_scores) if s >= 0.65] + [n for n, s in zip(nice, nice_scores) if s >= 0.65]
        missing = [r for r, s in zip(req, req_scores) if s < 0.65]

        suggestions = [self.learning_map.get(ms, f"Build hands-on project and course track for {ms}.") for ms in missing]

        return MatchResult(
            candidate_id=candidate.candidate_id,
            score=round(final, 4),
            above_threshold=final >= self.threshold,
            matched_skills=matched,
            missing_skills=missing,
            upskilling_suggestions=suggestions,
            details={
                "required_score": round(req_score, 4),
                "nice_to_have_score": round(nice_score, 4),
                "experience_depth": round(exp_depth, 4),
            },
        )
