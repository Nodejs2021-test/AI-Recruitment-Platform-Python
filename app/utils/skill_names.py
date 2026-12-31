"""One place that decides when two skill names mean the same skill."""
import re
from typing import Dict, List

# Preferred name -> other spellings. Spelling differences in case, spaces, dots and hyphens are
# handled by skill_key(), so only real alternatives are listed.
_KNOWN_SKILLS: Dict[str, List[str]] = {
    "JavaScript": ["js", "ecmascript", "es6"], "TypeScript": ["ts"], "Python": ["python3"], "Java": [], "C++": ["cpp"],
    "C#": ["csharp", "c sharp"], "Go": ["golang"], "Rust": [], "PHP": [], "Ruby": [], "Kotlin": [], "Swift": [],
    "Scala": [], "Dart": [], "MATLAB": [], "Perl": [], "Bash": ["shell scripting", "bash scripting"], "PowerShell": [],
    "HTML": ["html5"], "CSS": ["css3"], "Sass": ["scss"], "Tailwind CSS": ["tailwind"], "Bootstrap": [],
    "jQuery": [], "React": ["react js"], "React Native": [], "Redux": ["redux toolkit"], "Next.js": [],
    "Angular": ["angular js"], "Vue.js": ["vue"], "Nuxt.js": ["nuxt"], "Svelte": [], "Webpack": [], "Vite": [],
    "Node.js": ["node"], "Express.js": ["express"], "NestJS": ["nest"], "Django": [], "Django REST Framework": ["drf"],
    "Flask": [], "FastAPI": [], "Spring Boot": [], "Hibernate": [], "Laravel": [], "Symfony": [], "CodeIgniter": [],
    "Ruby on Rails": ["rails", "ror"], ".NET": ["dotnet", "dot net", ".net framework", ".net core"], "ASP.NET": ["asp.net core", "asp.net mvc"],
    "GraphQL": [], "REST APIs": ["rest api", "restful api", "restful apis", "rest", "restful services", "restful web services"],
    "Microservices": ["microservice architecture", "microservices architecture"],
    "SQL": [], "MySQL": [], "PostgreSQL": ["postgres", "postgre"], "SQLite": [], "Microsoft SQL Server": ["sql server", "mssql", "ms sql", "ms sql server"],
    "Oracle Database": ["oracle", "oracle db"], "MongoDB": ["mongo"], "Redis": [], "Cassandra": ["apache cassandra"], "DynamoDB": ["amazon dynamodb", "aws dynamodb"],
    "Elasticsearch": ["elastic search"], "Firebase": [], "Supabase": [], "SQLAlchemy": [], "Prisma": [],
    "Docker": [], "Kubernetes": ["k8s"], "Terraform": [], "Ansible": [], "Jenkins": [], "GitHub Actions": [], "GitLab CI": ["gitlab ci/cd"],
    "CI/CD": ["ci cd", "cicd", "ci/cd pipelines", "continuous integration"], "Git": [], "GitHub": [], "GitLab": [], "Jira": [],
    "AWS": ["amazon web services"], "Microsoft Azure": ["azure"], "Google Cloud": ["gcp", "google cloud platform"],
    "Linux": [], "Nginx": [], "Apache Kafka": ["kafka"], "RabbitMQ": [], "Celery": [],
    "Machine Learning": ["ml"], "Deep Learning": [], "Natural Language Processing": ["nlp"], "Computer Vision": [],
    "TensorFlow": [], "PyTorch": [], "Keras": [], "scikit-learn": ["sklearn"], "Pandas": [], "NumPy": [], "OpenCV": [], "LangChain": [],
    "Apache Spark": ["spark", "pyspark"], "Hadoop": ["apache hadoop"], "Airflow": ["apache airflow"], "Tableau": [], "Power BI": [],
    "Microsoft Excel": ["excel", "ms excel"], "Selenium": [], "Cypress": [], "Playwright": [], "Jest": [], "pytest": [], "JUnit": [], "Postman": [],
    "Figma": [], "Adobe Photoshop": ["photoshop"], "Agile": ["agile methodology", "agile methodologies"], "Scrum": [],
    "Object-Oriented Programming": ["oop", "oops", "object oriented design"], "Data Structures and Algorithms": ["dsa", "data structures & algorithms", "data structures"],
    "Salesforce": [], "SAP": [], "WordPress": [], "Flutter": [], "Android": ["android development"], "iOS": ["ios development"],
}

# Ordinary words as well as skills: only trusted when the AI, which reads the context, reports them.
_AMBIGUOUS = {
    "go", "rust", "swift", "express", "rest", "node", "nest", "spark", "oracle", "excel", "agile", "dart", "rails",
    "ml", "ts", "js", "sap", "vite", "jest", "postgre", "data structures", "oops", "ror", "ruby", "perl",
}


def skill_key(name: str) -> str:
    """Comparison key: React.js, ReactJS and "react js" share one; C, C++ and C# do not."""
    key = re.sub(r"[\s._\-]+", "", str(name or "").strip().lower())
    return _ALIASES.get(key, key)


_ALIASES: Dict[str, str] = {}
_NAMES: Dict[str, str] = {}
for _name, _others in _KNOWN_SKILLS.items():
    _key = re.sub(r"[\s._\-]+", "", _name.lower())
    _NAMES[_key] = _name
    for _other in [_name, *_others]:
        _ALIASES[re.sub(r"[\s._\-]+", "", _other.lower())] = _key


def display_name(name: str) -> str:
    """The preferred spelling of a known skill, otherwise the name as written."""
    cleaned = " ".join(str(name or "").split()).strip(" ,;:|•*-–")[:100]
    return _NAMES.get(skill_key(cleaned), cleaned)


def _mentions(text: str, phrase: str) -> bool:
    """Whole-word search that tolerates "Node.js" / "NodeJS" / "node js" and keeps C, C++ and C# apart."""
    parts = [re.escape(part) for part in re.split(r"[\s._\-]+", phrase.lower()) if part]
    if not parts:
        return False
    return re.search(r"(?<![a-z0-9+#])" + r"[\s._\-]*".join(parts) + r"(?![a-z0-9+#])", text) is not None


def spellings(name: str) -> List[str]:
    known = _NAMES.get(skill_key(name))
    return [name, *([known, *_KNOWN_SKILLS[known]] if known else [])]


def is_mentioned(name: str, text: str) -> bool:
    """Whether a CV supports a skill the AI reported."""
    lowered = " ".join(text.lower().split())
    if any(_mentions(lowered, spelling) for spelling in spellings(name)):
        return True
    # "Team leadership" is supported by "led the team, leadership of ..."; every word must appear.
    words = [word for word in re.findall(r"[a-z0-9+#]+", name.lower()) if word not in ("and", "of", "the", "with")]
    return len(words) > 1 and all(_mentions(lowered, word) for word in words)


def known_skills_in(text: str) -> List[str]:
    """Well-known technologies named in a text, except names that are also ordinary words."""
    lowered = " ".join(text.lower().split())
    found = []
    for name, others in _KNOWN_SKILLS.items():
        if any(spelling.lower() not in _AMBIGUOUS and _mentions(lowered, spelling) for spelling in [name, *others]):
            found.append(name)
    return found


_SKILL_HEADING = re.compile(
    r"^\W*(?:(?:technical|core|key|professional|it|computer|programming)\s+)*(?:skills?|technologies|tech(?:nology)?\s+stack|competenc(?:y|ies))"
    r"(?:\s*(?:&|and)\s*\w+)?(?:\s+set)?\s*(?::\s*(?P<rest>.*))?$", re.I)
_OTHER_HEADING = re.compile(
    r"^\W*(?:work|professional|employment|career|academic|personal|key)?\s*"
    r"(?:experience|history|education|projects?|summary|profile|objective|certifications?|achievements?|awards|hobbies|interests|"
    r"references|declaration|languages known|qualifications?|publications|internships?|responsibilities)\b[^,|]{0,25}$", re.I)


def listed_skills_in(text: str) -> List[str]:
    """Entries of comma-style lists under a "Technical Skills" heading."""
    found: List[str] = []
    in_section = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        heading = _SKILL_HEADING.match(line)
        if heading:
            in_section, line = True, (heading.group("rest") or "").strip()
        elif _OTHER_HEADING.match(line):
            in_section = False
        if not in_section or not line:
            continue
        # "Databases: MySQL, Redis" -> the part after the label
        line = re.sub(r"^[^:,|]{2,40}:\s*", "", line)
        items = [item.strip(" .•*-–\t") for item in re.split(r"[,;|•·]", re.sub(r"\([^)]*\)", " ", line))]
        items = [item for item in items if item]
        if len(items) >= 2 and all(len(item.split()) <= 4 and len(item) <= 40 for item in items):
            found.extend(item for item in items if re.search(r"[A-Za-z]", item))
    return found
