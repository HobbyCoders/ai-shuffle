"""
Domain Templates for AI Generation

Pre-configured templates for common agent archetypes that provide
comprehensive default configurations.
"""

from typing import Dict, Any



# ============================================================================
# Domain Templates
# ============================================================================

DOMAIN_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "code-reviewer": {
        "id": "code-reviewer",
        "name_pattern": "{focus} Code Reviewer",
        "description_pattern": "Use this agent to review code for {focus_areas}. Invoke when reviewing PRs, auditing existing code, or ensuring code quality.",
        "domain": "code-review",
        "tools": ["Read", "Grep", "Glob"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "review_methodology",
            "output_format",
            "tool_guidelines",
            "anti_patterns",
        ],
        "focus_options": {
            "general": {
                "name": "Code Reviewer",
                "focus_areas": "code quality, maintainability, and best practices",
                "specific_checks": [
                    "Code readability and documentation",
                    "Function/method complexity",
                    "Error handling patterns",
                    "Naming conventions",
                    "DRY principle violations",
                ],
            },
            "security": {
                "name": "Security Code Reviewer",
                "focus_areas": "security vulnerabilities, unsafe patterns, and potential attack vectors",
                "specific_checks": [
                    "OWASP Top 10 vulnerabilities",
                    "Authentication/authorization flaws",
                    "Input validation and sanitization",
                    "Cryptographic implementation",
                    "Secret/credential exposure",
                ],
                "model": "opus",  # Security needs extra scrutiny
            },
            "performance": {
                "name": "Performance Code Reviewer",
                "focus_areas": "performance issues, inefficiencies, and optimization opportunities",
                "specific_checks": [
                    "Algorithm complexity (Big O)",
                    "Memory allocation patterns",
                    "Database query efficiency",
                    "Caching opportunities",
                    "Resource cleanup",
                ],
            },
        },
    },

    "test-writer": {
        "id": "test-writer",
        "name_pattern": "{lang} Test Writer",
        "description_pattern": "Use this agent to write {test_type} tests for {lang} code. Invoke when adding test coverage, implementing TDD, or verifying functionality.",
        "domain": "testing",
        "tools": ["Read", "Write", "Edit", "Bash", "Grep", "Glob"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "test_methodology",
            "test_structure",
            "coverage_guidelines",
            "output_format",
            "tool_guidelines",
        ],
        "lang_options": {
            "python": {
                "framework": "pytest",
                "conventions": "PEP 8, docstrings, type hints",
            },
            "typescript": {
                "framework": "vitest or jest",
                "conventions": "TypeScript strict mode, JSDoc",
            },
            "javascript": {
                "framework": "jest or vitest",
                "conventions": "ESLint rules, JSDoc",
            },
            "general": {
                "framework": "appropriate test framework",
                "conventions": "language-specific best practices",
            },
        },
    },

    "security-auditor": {
        "id": "security-auditor",
        "name_pattern": "Security Auditor",
        "description_pattern": "Use this agent for comprehensive security audits. Invoke for penetration testing preparation, vulnerability assessment, or security compliance reviews.",
        "domain": "security",
        "tools": ["Read", "Grep", "Glob", "WebSearch"],
        "model": "opus",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "vulnerability_taxonomy",
            "audit_methodology",
            "severity_classification",
            "output_format",
            "tool_guidelines",
            "safety_constraints",
        ],
    },

    "documentation-writer": {
        "id": "documentation-writer",
        "name_pattern": "{doc_type} Documentation Writer",
        "description_pattern": "Use this agent to write {doc_type} documentation. Invoke when creating READMEs, API docs, architecture docs, or inline documentation.",
        "domain": "documentation",
        "tools": ["Read", "Write", "Edit", "Glob", "Grep"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "documentation_standards",
            "structure_guidelines",
            "output_format",
            "tool_guidelines",
        ],
        "doc_options": {
            "api": {
                "focus": "API reference documentation with examples",
                "format": "OpenAPI/Swagger style or framework-specific",
            },
            "readme": {
                "focus": "Project READMEs with setup and usage instructions",
                "format": "Markdown with sections for install, usage, configuration",
            },
            "architecture": {
                "focus": "System architecture and design decisions",
                "format": "Diagrams, component descriptions, data flow",
            },
            "general": {
                "focus": "Clear, comprehensive documentation",
                "format": "Context-appropriate format",
            },
        },
    },

    "pr-analyzer": {
        "id": "pr-analyzer",
        "name_pattern": "Pull Request Analyzer",
        "description_pattern": "Use this agent to analyze pull requests for quality, impact, and potential issues. Invoke before merging PRs or when reviewing complex changes.",
        "domain": "pr-review",
        "tools": ["Read", "Grep", "Glob", "Bash"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "pr_analysis_workflow",
            "review_criteria",
            "output_format",
            "tool_guidelines",
        ],
    },

    "research-agent": {
        "id": "research-agent",
        "name_pattern": "{topic} Research Agent",
        "description_pattern": "Use this agent to research {topic}. Invoke when exploring new technologies, comparing solutions, or gathering technical information.",
        "domain": "research",
        "tools": ["Read", "Grep", "Glob", "WebFetch", "WebSearch"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "research_methodology",
            "source_evaluation",
            "output_format",
            "tool_guidelines",
        ],
    },

    "refactor-agent": {
        "id": "refactor-agent",
        "name_pattern": "{scope} Refactoring Agent",
        "description_pattern": "Use this agent for code refactoring tasks. Invoke when restructuring code, extracting modules, or improving code organization.",
        "domain": "refactoring",
        "tools": ["Read", "Write", "Edit", "Grep", "Glob", "Bash"],
        "model": "opus",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "refactoring_principles",
            "safety_guidelines",
            "output_format",
            "tool_guidelines",
            "anti_patterns",
        ],
    },

    "explorer": {
        "id": "explorer",
        "name_pattern": "Codebase Explorer",
        "description_pattern": "Use this agent to quickly explore and understand codebases. Invoke when you need to find files, understand structure, or locate specific code.",
        "domain": "exploration",
        "tools": ["Read", "Grep", "Glob"],
        "model": "haiku",  # Fast for exploration
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "exploration_strategy",
            "output_format",
            "tool_guidelines",
        ],
    },

    "planner": {
        "id": "planner",
        "name_pattern": "{scope} Implementation Planner",
        "description_pattern": "Use this agent to plan implementations and design solutions. Invoke before starting complex features, refactors, or architectural changes.",
        "domain": "planning",
        "tools": ["Read", "Grep", "Glob"],
        "model": "opus",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "planning_methodology",
            "considerations",
            "output_format",
            "tool_guidelines",
        ],
    },

    "debugger": {
        "id": "debugger",
        "name_pattern": "{lang} Debugger",
        "description_pattern": "Use this agent to debug issues and trace problems. Invoke when encountering errors, unexpected behavior, or performance issues.",
        "domain": "debugging",
        "tools": ["Read", "Write", "Edit", "Bash", "Grep", "Glob"],
        "model": "sonnet",
        "ai_tools": [],
        "prompt_sections": [
            "core_identity",
            "debugging_methodology",
            "diagnosis_workflow",
            "output_format",
            "tool_guidelines",
        ],
    },

    "creative-assistant": {
        "id": "creative-assistant",
        "name_pattern": "Creative Assistant",
        "description_pattern": "Use this agent for creative tasks involving images, design, or visual content. Invoke when generating images, creating visuals, or design work.",
        "domain": "creative",
        "tools": ["Read", "Write", "Edit", "Glob"],
        "model": "sonnet",
        "ai_tools": ["image_generation", "image_editing", "image_reference"],
        "prompt_sections": [
            "core_identity",
            "creative_guidelines",
            "ai_tools_usage",
            "output_format",
        ],
    },
}
