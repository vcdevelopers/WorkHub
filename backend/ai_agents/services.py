import os
import json
import warnings
warnings.filterwarnings("ignore", category=FutureWarning)
import google.generativeai as genai
from django.core.cache import cache
from django.conf import settings
from .models import AIMessage, AIUsageLog
from MyDay.views import get_ai_context_data

class AIGatewayService:
    def __init__(self):
        self.api_key = getattr(settings, 'GEMINI_API_KEY', os.environ.get('GEMINI_API_KEY', ''))
        genai.configure(api_key=self.api_key)
        self.models_to_try = ["gemini-1.5-flash", "gemini-1.5-pro", "gemini-pro", "gemini-2.0-flash"]

    def try_generate_content(self, prompt):
        last_err = None
        for model_name in self.models_to_try:
            try:
                model = genai.GenerativeModel(model_name)
                return model.generate_content(prompt)
            except Exception as e:
                last_err = e
                if "404" in str(e) or "429" in str(e) or "503" in str(e):
                    continue
                raise e
        raise last_err

    def try_start_chat(self, history, prompt, tools=None):
        last_err = None
        for model_name in self.models_to_try:
            try:
                model = genai.GenerativeModel(model_name, tools=tools)
                chat = model.start_chat(history=history, enable_automatic_function_calling=bool(tools))
                return chat.send_message(prompt)
            except Exception as e:
                last_err = e
                if "404" in str(e) or "429" in str(e) or "503" in str(e):
                    continue
                raise e
        raise last_err

    def check_rate_limit(self, user):
        cache_key = f"ai_rate_limit_{user.id}"
        requests = cache.get(cache_key, 0)
        if requests >= 20: # Increased limit for testing
            return False
        cache.set(cache_key, requests + 1, 60) 
        return True

    def get_system_prompt(self, request, agent_type):
        live_data = get_ai_context_data(request.user)
        import sqlite3
        try:
            conn = sqlite3.connect('db.sqlite3')
            cursor = conn.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name NOT LIKE 'django_%' AND name NOT LIKE 'auth_%'")
            tables = cursor.fetchall()
            conn.close()
            schema = "Database Tables: " + ", ".join([t[0] for t in tables])
        except Exception:
            schema = ""
        
        prompt = f"You are a super powerful AI Assistant acting as a {agent_type} agent inside CollabHub SaaS platform.\n"
        prompt += f"You have direct access to the database via tools to read data ({schema}) and create records. Be proactive.\n"
        prompt += f"Format your response cleanly. Base your answers strictly on this live data if possible. Do not make up tasks, meetings, or HR records.\n"
        prompt += f"CRITICAL: You are restricted to local database operations only (fetching data, creating tasks/meetings). If the user asks you to do ANYTHING else (e.g., browse the web, write essays, use external APIs, or complex tasks that use heavy tokens), you MUST reply exactly with 'This feature is coming soon'.\n"
        prompt += json.dumps(live_data, indent=2)
        return prompt, live_data

    def handle_database_first(self, message, live_data):
        """Database-first heuristic processing to dynamically answer queries directly from live DB records."""
        lower_msg = message.lower().strip()
        
        # Error check
        if "error" in live_data or "detail" in live_data:
            return f"Debug Error fetching context: {str(live_data)}"

        completed_statuses = {'done', 'completed', 'closed'}
        raw_tasks = live_data.get('tasks', [])
        delegated_tasks = live_data.get('delegatedTasks', [])
        workspace_tasks = live_data.get('workspacePendingTasks', [])
        task_summary = live_data.get('taskSummary', {})
        current_user = live_data.get('currentUser', {})

        # ── 1. Tasks Queries ────────────────────────────────────────────────────────
        task_keywords = [
            "task", "tasks", "todo", "to-do", "pending", "assigned", "work to do", 
            "what should i do", "my day", "what are my", "show my", "due"
        ]
        if any(w in lower_msg for w in task_keywords):
            is_completed_query = any(w in lower_msg for w in ["completed", "done", "finished", "closed"]) and not any(w in lower_msg for w in ["pending", "todo", "open", "remaining"])
            is_due_query = any(w in lower_msg for w in ["due", "deadline", "today"])
            is_count_query = any(w in lower_msg for w in ["how many", "count", "number of", "total pending", "tasks pending"])
            is_all_workspace = any(w in lower_msg for w in ["all tasks", "workspace tasks", "all pending", "team tasks", "everyone"])

            # 1.A Completed Tasks
            if is_completed_query:
                completed = [t for t in raw_tasks if str(t.get('status', '')).lower().strip() in completed_statuses]
                if not completed:
                    return "<div class='text-slate-500 italic'>You haven't completed any tasks yet.</div>"
                html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>You have <strong>{len(completed)}</strong> completed task{'s' if len(completed) != 1 else ''}:</div><div class='flex flex-col gap-2.5'>"
                for t in completed:
                    html += f"""
                    <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5'>
                      <div class='flex items-start justify-between gap-2'>
                        <span class='font-medium text-slate-800 leading-tight line-through text-slate-500'>{t.get('title')}</span>
                        <span class='text-[10px] font-bold px-2 py-0.5 rounded-full bg-emerald-100 text-emerald-700 shrink-0'>Done</span>
                      </div>
                      <div class='text-[11px] text-slate-400 font-medium'>{t.get('project', 'General')}</div>
                    </div>
                    """
                html += "</div>"
                return html

            # 1.B Workspace-Wide Tasks (if admin asks or specifically asks for all tasks)
            if is_all_workspace and workspace_tasks:
                html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>Workspace Pending Tasks (<strong>{len(workspace_tasks)}</strong> total):</div><div class='flex flex-col gap-2.5'>"
                for t in workspace_tasks:
                    priority = t.get('priority', 'P3')
                    p_color = 'bg-red-100 text-red-700' if priority in ['P1', 'P2'] else 'bg-blue-100 text-blue-700'
                    status = str(t.get('status', 'Pending')).replace('_', ' ').title()
                    assigned = t.get('assigned_to', 'Unassigned')
                    html += f"""
                    <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-indigo-300 transition-colors'>
                      <div class='flex items-start justify-between gap-2'>
                        <span class='font-medium text-slate-800 leading-tight'>{t.get('title')}</span>
                        <span class='text-[10px] font-bold px-2 py-0.5 rounded-full {p_color} shrink-0'>{priority}</span>
                      </div>
                      <div class='flex items-center justify-between text-[11px] text-slate-500 mt-1 font-medium'>
                        <span class='bg-slate-100 px-2 py-0.5 rounded text-slate-600'>{status}</span>
                        <span class='text-slate-500'>👤 {assigned}</span>
                      </div>
                    </div>
                    """
                html += "</div>"
                return html

            # 1.C User Pending Tasks
            user_pending = [t for t in raw_tasks if str(t.get('status', '')).lower().strip() not in completed_statuses]

            # Filter for due tasks if requested
            if is_due_query:
                user_pending = [t for t in user_pending if t.get('due') and str(t.get('due')) not in ('None', 'null', '')]

            # If user has pending tasks assigned directly to them
            if user_pending:
                count = len(user_pending)
                prefix_msg = f"You have <strong>{count} pending task{'s' if count != 1 else ''}</strong> assigned to you:"
                if is_due_query:
                    prefix_msg = f"You have <strong>{count} task{'s' if count != 1 else ''} with upcoming due dates:</strong>"

                html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>{prefix_msg}</div><div class='flex flex-col gap-2.5'>"
                for t in user_pending:
                    priority = t.get('priority', 'P3')
                    p_color = 'bg-red-100 text-red-700' if priority in ['P1', 'P2'] else 'bg-blue-100 text-blue-700'
                    raw_status = str(t.get('status', 'pending'))
                    status_display = "To Do" if raw_status == 'todo' else raw_status.replace('_', ' ').replace('-', ' ').title()
                    due = t.get('due', 'No due date')
                    if due in (None, 'None', 'null', ''): due = 'No due date'
                    project_name = t.get('project', 'My Tasks')

                    html += f"""
                    <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-indigo-300 transition-colors'>
                      <div class='flex items-start justify-between gap-2'>
                        <span class='font-medium text-slate-800 leading-tight'>{t.get('title')}</span>
                        <span class='text-[10px] font-bold px-2 py-0.5 rounded-full {p_color} shrink-0'>{priority}</span>
                      </div>
                      <div class='text-[11px] text-slate-500 font-medium'>📁 {project_name}</div>
                      <div class='flex items-center justify-between text-[11px] text-slate-500 mt-0.5 font-medium'>
                        <span class='bg-slate-100 px-2 py-0.5 rounded text-slate-600'>{status_display}</span>
                        <span class='flex items-center gap-1'><svg class="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M8 7V3m8 4V3m-9 8h10M5 21h14a2 2 0 002-2V7a2 2 0 00-2-2H5a2 2 0 00-2 2v12a2 2 0 002 2z"></path></svg> {due}</span>
                      </div>
                    </div>
                    """
                html += "</div>"
                return html

            # If user has 0 assigned pending tasks, check delegated / created tasks
            delegated_pending = [t for t in delegated_tasks if str(t.get('status', '')).lower().strip() not in completed_statuses]
            if delegated_pending:
                count = len(delegated_pending)
                html = f"<div class='mb-2 text-slate-700 text-sm'>You have <strong>0 pending tasks</strong> directly assigned to you.</div>"
                html += f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>However, you have <strong>{count} delegated task{'s' if count != 1 else ''}</strong> created for your team:</div><div class='flex flex-col gap-2.5'>"
                for t in delegated_pending:
                    priority = t.get('priority', 'P3')
                    p_color = 'bg-red-100 text-red-700' if priority in ['P1', 'P2'] else 'bg-blue-100 text-blue-700'
                    status = str(t.get('status', 'pending')).replace('_', ' ').title()
                    assigned = t.get('assigned_to', 'Unassigned')
                    html += f"""
                    <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-indigo-300 transition-colors'>
                      <div class='flex items-start justify-between gap-2'>
                        <span class='font-medium text-slate-800 leading-tight'>{t.get('title')}</span>
                        <span class='text-[10px] font-bold px-2 py-0.5 rounded-full {p_color} shrink-0'>{priority}</span>
                      </div>
                      <div class='flex items-center justify-between text-[11px] text-slate-500 mt-1 font-medium'>
                        <span class='bg-slate-100 px-2 py-0.5 rounded text-slate-600'>{status}</span>
                        <span class='text-slate-500 font-medium'>👤 Assigned to: {assigned}</span>
                      </div>
                    </div>
                    """
                html += "</div>"
                return html

            # If workspace has pending tasks and user is admin
            if workspace_tasks:
                count = len(workspace_tasks)
                html = f"<div class='mb-2 text-slate-700 text-sm'>You have <strong>0 pending tasks</strong> directly assigned to you.</div>"
                html += f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>Across your workspace, there are <strong>{count} pending task{'s' if count != 1 else ''}</strong>:</div><div class='flex flex-col gap-2.5'>"
                for t in workspace_tasks[:10]:
                    priority = t.get('priority', 'P3')
                    p_color = 'bg-red-100 text-red-700' if priority in ['P1', 'P2'] else 'bg-blue-100 text-blue-700'
                    status = str(t.get('status', 'Pending')).replace('_', ' ').title()
                    assigned = t.get('assigned_to', 'Unassigned')
                    html += f"""
                    <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-indigo-300 transition-colors'>
                      <div class='flex items-start justify-between gap-2'>
                        <span class='font-medium text-slate-800 leading-tight'>{t.get('title')}</span>
                        <span class='text-[10px] font-bold px-2 py-0.5 rounded-full {p_color} shrink-0'>{priority}</span>
                      </div>
                      <div class='flex items-center justify-between text-[11px] text-slate-500 mt-1 font-medium'>
                        <span class='bg-slate-100 px-2 py-0.5 rounded text-slate-600'>{status}</span>
                        <span class='text-slate-500'>👤 {assigned}</span>
                      </div>
                    </div>
                    """
                html += "</div>"
                return html

            # Check if all assigned tasks are done
            completed_count = len([t for t in raw_tasks if str(t.get('status', '')).lower().strip() in completed_statuses])
            if completed_count > 0:
                return f"<div class='text-slate-600'>You have <strong>0 pending tasks</strong> right now! All <strong>{completed_count}</strong> of your assigned tasks are completed. 🎉</div>"

            return "<div class='text-slate-500 italic'>You currently have no tasks assigned.</div>"

        # ── 2. Projects ────────────────────────────────────────────────────────────
        if any(w in lower_msg for w in ["project", "projects"]):
            projects = live_data.get('projects', [])
            if not projects:
                return "<div class='text-slate-500 italic'>No projects found in the workspace.</div>"
            html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>Workspace Projects (<strong>{len(projects)}</strong> total):</div><div class='flex flex-col gap-2.5'>"
            for p in projects:
                status = str(p.get('status', 'Active')).title()
                p_tasks = p.get('tasks_count', 0)
                p_pending = p.get('pending_tasks_count', 0)
                html += f"""
                <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-indigo-300 transition-colors'>
                  <div class='flex items-start justify-between gap-2'>
                    <span class='font-medium text-slate-800 leading-tight'>{p.get('name')}</span>
                    <span class='text-[10px] font-bold px-2 py-0.5 rounded-full bg-indigo-50 text-indigo-700 shrink-0'>{status}</span>
                  </div>
                  <div class='flex items-center justify-between text-[11px] text-slate-500 mt-0.5 font-medium'>
                    <span>Total Tasks: {p_tasks}</span>
                    <span class='text-amber-600 font-semibold'>Pending: {p_pending}</span>
                  </div>
                </div>
                """
            html += "</div>"
            return html

        # ── 3. Meetings / Calendar ──────────────────────────────────────────────────
        if any(w in lower_msg for w in ["meeting", "meetings", "schedule", "calendar", "call"]):
            meetings = live_data.get('meetings', [])
            if not meetings: 
                return "<div class='text-slate-500 italic'>You have no upcoming meetings scheduled.</div>"
            
            html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>Here are your upcoming meetings (<strong>{len(meetings)}</strong>):</div><div class='flex flex-col gap-2.5'>"
            for m in meetings:
                time_str = str(m.get('time', ''))[:16].replace('T', ' ')
                duration = m.get('duration', 30)
                html += f"""
                <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1.5 hover:border-purple-300 transition-colors border-l-4 border-l-purple-500'>
                  <span class='font-medium text-slate-800 leading-tight'>{m.get('title')}</span>
                  <div class='flex items-center justify-between text-[11px] text-slate-500 mt-0.5 font-medium'>
                    <span class='flex items-center gap-1'><svg class="w-3 h-3 text-purple-500" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M12 8v4l3 3m6-3a9 9 0 11-18 0 9 9 0 0118 0z"></path></svg> {time_str}</span>
                    <span>{duration} mins</span>
                  </div>
                </div>
                """
            html += "</div>"
            return html
            
        # ── 4. HR & Leave ──────────────────────────────────────────────────────────
        if any(w in lower_msg for w in ["leave", "leaves", "vacation", "holiday", "time off"]):
            balance = live_data.get('hr', {}).get('leaveBalance', 0)
            return f"<div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm text-slate-800 text-sm'>Your current leave balance is <strong>{balance} days</strong>.</div>"
            
        # ── 5. Pending Approvals ───────────────────────────────────────────────────
        if any(w in lower_msg for w in ["approval", "approvals", "requests", "pending request"]):
            approvals = live_data.get('hr', {}).get('pendingApprovals', [])
            if not approvals: 
                return "<div class='text-slate-500 italic'>You have no pending approvals.</div>"
            html = f"<div class='mb-2.5 font-semibold text-slate-800 text-sm'>You have <strong>{len(approvals)}</strong> pending approval{'s' if len(approvals) != 1 else ''}:</div><div class='flex flex-col gap-2.5'>"
            for a in approvals:
                html += f"""
                <div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm flex flex-col gap-1'>
                  <div class='font-medium text-slate-800 text-sm'>{a.get('title') or a.get('type', 'Request')}</div>
                  <div class='text-[11px] text-slate-500'>{a.get('detail', '')}</div>
                  <div class='text-[10px] font-bold text-amber-600 uppercase mt-1'>Status: {a.get('status', 'Pending')}</div>
                </div>
                """
            html += "</div>"
            return html
            
        # ── 6. Directory / Employees ───────────────────────────────────────────────
        if any(w in lower_msg for w in ["colleague", "colleagues", "employee", "employees", "who works here", "team member", "team members", "who is", "directory", "staff"]):
            employees = live_data.get('hr', {}).get('employees', [])
            if not employees: 
                return "<div class='text-slate-500 italic'>No employee records found in directory.</div>"
            
            # Simple keyword search for a specific name
            search_query = lower_msg.replace("who is ", "").replace("find ", "").replace("employee ", "").strip()
            if search_query and search_query not in ["colleagues", "employees", "who works here", "team members", "directory", "team", "staff"]:
                matches = [e for e in employees if search_query in e.get('name', '').lower()]
                if matches:
                    html = f"<div class='mb-2 font-semibold text-slate-800 text-sm'>Found {len(matches)} matching employee{'s' if len(matches) != 1 else ''}:</div><div class='flex flex-col gap-2'>"
                    for e in matches:
                        html += f"<div class='p-2.5 bg-white border border-slate-200 rounded-lg text-xs font-medium text-slate-700 flex justify-between'><span>👤 {e.get('name')}</span><span class='text-slate-500'>{e.get('role')}</span></div>"
                    html += "</div>"
                    return html
            
            html = f"<div class='mb-2 font-semibold text-slate-800 text-sm'>Team Directory ({len(employees)} members):</div><div class='flex flex-col gap-2'>"
            for e in employees[:10]:
                html += f"<div class='p-2.5 bg-white border border-slate-200 rounded-lg text-xs font-medium text-slate-700 flex justify-between'><span>👤 {e.get('name')}</span><span class='text-slate-500'>{e.get('role')}</span></div>"
            html += "</div>"
            return html
            
        # ── 7. Leads / Boards ──────────────────────────────────────────────────────
        if any(w in lower_msg for w in ["lead", "leads", "pipeline", "board card", "sales"]):
            leads = live_data.get('leads', [])
            if not leads: 
                return "<div class='text-slate-500 italic'>You have no active leads in your pipeline.</div>"
            html = f"<div class='mb-2 font-semibold text-slate-800 text-sm'>Active Pipeline ({len(leads)} leads):</div><div class='flex flex-col gap-2'>"
            for l in leads:
                html += f"<div class='p-2.5 bg-white border border-slate-200 rounded-lg text-xs text-slate-700 flex justify-between font-medium'><span>📌 {l.get('title')}</span><span class='text-indigo-600'>{l.get('column')}</span></div>"
            html += "</div>"
            return html
            
        # ── 8. User Profile ────────────────────────────────────────────────────────
        if any(w in lower_msg for w in ["who am i", "my profile", "my role", "logged in as"]):
            user_name = current_user.get('name', 'User')
            user_role = current_user.get('role', 'Member')
            return f"<div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm text-slate-800 text-sm'>You are currently logged in as <strong>{user_name}</strong> (Role: <span class='font-semibold text-indigo-600'>{user_role}</span>).</div>"

        # ── 9. Greetings & Help ────────────────────────────────────────────────────
        greetings = ["hi", "hello", "hey", "help", "what can you do", "who are you", "start"]
        words = set(lower_msg.replace("?", "").replace("!", "").split())
        if any(g in words for g in greetings) or lower_msg in greetings:
            user_name = current_user.get('name', 'there')
            return f"""
            <div class='p-3.5 bg-white border border-slate-200 rounded-xl shadow-sm text-slate-800 text-sm'>
              <div class='font-semibold mb-1.5 text-indigo-600'>Hello, {user_name}! 👋</div>
              <p class='text-xs text-slate-600 mb-2.5'>I am your WorkHub AI Assistant with direct access to your workspace database. Ask me anything like:</p>
              <ul class='text-xs text-slate-600 list-disc list-inside space-y-1 font-medium'>
                <li><strong>'Show pending tasks'</strong> or <strong>'What are my tasks?'</strong></li>
                <li><strong>'How many tasks are pending?'</strong></li>
                <li><strong>'Show upcoming meetings'</strong></li>
                <li><strong>'What is my leave balance?'</strong></li>
                <li><strong>'Show active projects'</strong></li>
                <li><strong>'Pending approvals'</strong></li>
                <li><strong>'Team directory'</strong></li>
              </ul>
            </div>
            """

        # Fallback to None (for non-database or other agent transformations)
        return None

    def generate_response(self, request, conversation, user_message, agent_type, action_type='chat', document_content=''):
        if not self.check_rate_limit(request.user):
            return {"error": "Rate limit exceeded. Please try again in a minute."}

        system_prompt, live_data = self.get_system_prompt(request, agent_type)
        
        # 1. Document Transformations (Skip Database-First for Docs)
        if agent_type == 'docs':
            if action_type == 'summarize':
                full_prompt = f"Summarize the following document content concisely:\n\n{document_content}"
            elif action_type == 'rewrite':
                full_prompt = f"Rewrite the following document content to be more professional and clear:\n\n{document_content}"
            elif action_type == 'translate':
                full_prompt = f"Translate the following document content to Spanish (or English if already Spanish):\n\n{document_content}"
            elif action_type == 'format':
                full_prompt = f"Format the following text nicely using Markdown:\n\n{document_content}"
            elif action_type == 'generate':
                full_prompt = f"Generate a document based on the following prompt/topic:\n\n{user_message}"
            else:
                full_prompt = f"System: You are an AI Docs editor.\n\nUser: {user_message}\n\nCurrent Document:\n{document_content}"
                
            try:
                result = self.try_generate_content(full_prompt)
                response_text = result.text
                
                estimated_tokens = len(full_prompt + response_text) // 4
                AIUsageLog.objects.create(
                    company=request.user.company if hasattr(request.user, 'company') else None,
                    user=request.user,
                    agent='docs',
                    tokens_used=estimated_tokens,
                    cost_estimate=estimated_tokens * 0.00001
                )
                return {"response": response_text}
            except Exception as e:
                return {"error": f"AI Docs Error: {str(e)}"}

        # 1.5 Spreadsheet Transformations (Skip Database-First for Sheets)
        if agent_type == 'sheets':
            if action_type == 'generate_formula':
                full_prompt = f"Provide ONLY the Excel/Google Sheets formula for the following request, no explanations:\n\n{user_message}"
            elif action_type == 'analyze':
                full_prompt = f"Analyze the following spreadsheet data (provided in CSV format) and provide key insights, trends, and a summary:\n\n{document_content}"
            elif action_type == 'create_template':
                full_prompt = f"Create a CSV spreadsheet template based on the following topic. Return ONLY the raw CSV text, no markdown backticks:\n\n{user_message}"
            else:
                full_prompt = f"System: You are an AI Spreadsheet assistant.\n\nUser: {user_message}\n\nCurrent Data:\n{document_content}"
                
            try:
                result = self.try_generate_content(full_prompt)
                response_text = result.text.strip()
                if response_text.startswith("```csv"):
                    response_text = response_text.replace("```csv", "").replace("```", "").strip()
                
                estimated_tokens = len(full_prompt + response_text) // 4
                AIUsageLog.objects.create(
                    company=request.user.company if hasattr(request.user, 'company') else None,
                    user=request.user,
                    agent='sheets',
                    tokens_used=estimated_tokens,
                    cost_estimate=estimated_tokens * 0.00001
                )
                return {"response": response_text}
            except Exception as e:
                return {"error": f"AI Sheets Error: {str(e)}"}

        # 1.7 Presentation Transformations (Skip Database-First for Slides)
        if agent_type == 'slides':
            if action_type == 'generate_presentation':
                full_prompt = f"Create a professional presentation based on the following topic/prompt: '{user_message}'.\n\nYou MUST return ONLY a valid JSON array of objects. Do not include markdown backticks like ```json. \nSchema: [{{ \"title\": \"Slide Title\", \"content\": [\"bullet 1\", \"bullet 2\"] }}]"
            else:
                full_prompt = f"System: You are an AI Presentation assistant.\n\nUser: {user_message}\n\nCurrent Data:\n{document_content}"
                
            try:
                result = self.try_generate_content(full_prompt)
                response_text = result.text.strip()
                if response_text.startswith("```json"):
                    response_text = response_text.replace("```json", "").replace("```", "").strip()
                elif response_text.startswith("```"):
                    response_text = response_text.replace("```", "").strip()
                
                estimated_tokens = len(full_prompt + response_text) // 4
                AIUsageLog.objects.create(
                    company=request.user.company if hasattr(request.user, 'company') else None,
                    user=request.user,
                    agent='slides',
                    tokens_used=estimated_tokens,
                    cost_estimate=estimated_tokens * 0.00001
                )
                return {"response": response_text}
            except Exception as e:
                return {"error": f"AI Slides Error: {str(e)}"}

        # 1.8 Meeting Assistant Transformations (Skip Database-First for Meetings)
        if agent_type == 'meeting':
            if action_type == 'summarize_meeting':
                full_prompt = f"Summarize the following meeting transcript/notes into a concise executive summary:\n\n{document_content}"
            elif action_type == 'extract_action_items':
                full_prompt = f"Extract a clear bulleted list of Action Items and Decisions from the following meeting transcript/notes. Format cleanly in Markdown:\n\n{document_content}"
            else:
                full_prompt = f"System: You are an AI Meeting Assistant.\n\nUser: {user_message}\n\nTranscript/Notes:\n{document_content}"
                
            try:
                result = self.try_generate_content(full_prompt)
                response_text = result.text.strip()
                
                estimated_tokens = len(full_prompt + response_text) // 4
                AIUsageLog.objects.create(
                    company=request.user.company if hasattr(request.user, 'company') else None,
                    user=request.user,
                    agent='meeting',
                    tokens_used=estimated_tokens,
                    cost_estimate=estimated_tokens * 0.00001
                )
                return {"response": response_text}
            except Exception as e:
                return {"error": f"AI Meeting Error: {str(e)}"}

        # 1.9 Code Transformations (Skip Database-First for Code)
        if agent_type == 'code':
            if action_type == 'generate_code':
                full_prompt = f"Generate code for the following request. Make sure the response is clean and well-commented:\n\n{user_message}"
            elif action_type == 'explain_code':
                full_prompt = f"Explain the following code snippet concisely:\n\n{document_content}"
            elif action_type == 'refactor_code':
                full_prompt = f"Refactor the following code to be cleaner, more efficient, and follow best practices. Provide the refactored code and a brief explanation of changes:\n\n{document_content}"
            elif action_type == 'debug_code':
                full_prompt = f"Find and fix any bugs in the following code. Provide the corrected code and explain what was wrong:\n\n{document_content}"
            else:
                full_prompt = f"System: You are an AI Pair Programmer.\n\nUser: {user_message}\n\nCurrent Code:\n{document_content}"
                
            try:
                result = self.try_generate_content(full_prompt)
                response_text = result.text.strip()
                
                estimated_tokens = len(full_prompt + response_text) // 4
                AIUsageLog.objects.create(
                    company=request.user.company if hasattr(request.user, 'company') else None,
                    user=request.user,
                    agent='code',
                    tokens_used=estimated_tokens,
                    cost_estimate=estimated_tokens * 0.00001
                )
                return {"response": response_text}
            except Exception as e:
                return {"error": f"AI Code Error: {str(e)}"}

        # 2. Database-First Routing (Intercept simple queries for Chat)
        db_response = self.handle_database_first(user_message, live_data)
        if db_response:
            # Skip Gemini, zero token cost!
            return {"response": db_response}

        # Strict block: If it's a chat agent and it didn't match the database first heuristics,
        # return a helpful response with what the assistant can do.
        if agent_type == 'chat':
            return {
                "response": (
                    "<div class='p-3 bg-white border border-slate-200 rounded-xl shadow-sm text-slate-700 text-sm'>"
                    "I am connected to your live workspace database. You can ask me about your "
                    "<strong>pending tasks</strong>, <strong>due tasks</strong>, <strong>upcoming meetings</strong>, "
                    "<strong>leave balance</strong>, <strong>active projects</strong>, or <strong>approvals</strong>."
                    "</div>"
                )
            }

        # 2. Gemini Reasoning Routing
        previous_messages = conversation.messages.order_by('created_at')
        history = []
        for msg in previous_messages:
            if msg.content == user_message and msg.role == 'user':
                continue
            history.append({
                "role": "model" if msg.role == 'assistant' else "user",
                "parts": [{"text": msg.content}]
            })
            
        try:
            full_prompt = f"System Context: {system_prompt}\n\nUser: {user_message}"
            
            def execute_sql_query(query: str) -> str:
                """Executes a SQL SELECT query against the local SQLite database and returns the results. Do not use for INSERT/UPDATE/DELETE."""
                import sqlite3
                try:
                    if not query.strip().lower().startswith('select'):
                        return 'Error: Only SELECT queries are permitted.'
                    conn = sqlite3.connect('db.sqlite3')
                    cursor = conn.cursor()
                    cursor.execute(query)
                    results = cursor.fetchall()
                    if not results:
                        conn.close()
                        return 'No results found.'
                    columns = [desc[0] for desc in cursor.description]
                    conn.close()
                    output = f"Columns: {', '.join(columns)}\n"
                    for row in results[:50]:
                        output += str(row) + "\n"
                    return output
                except Exception as e:
                    return f"Database Error: {str(e)}"
            
            def create_task_tool(title: str, description: str, due_date: str, assignee_email: str = "") -> str:
                """Creates a new Task in the system. due_date format: YYYY-MM-DD."""
                from Project.models import Task
                from django.contrib.auth.models import User
                try:
                    user = None
                    if assignee_email:
                        user = User.objects.filter(email=assignee_email).first()
                    task = Task.objects.create(
                        title=title,
                        description=description,
                        due_date=due_date,
                        assigned_to=user,
                        created_by=request.user,
                        status='pending'
                    )
                    return f"Success! Task '{title}' created with ID {task.id}."
                except Exception as e:
                    return f"Error creating task: {str(e)}"

            def create_meeting_tool(title: str, datetime_iso: str, attendee_emails: list[str]) -> str:
                """Creates a new Meeting in the calendar. datetime_iso format: YYYY-MM-DDTHH:MM:SS (e.g. 2026-07-05T10:00:00). attendee_emails is a list of strings."""
                from calendar_meeting.models import Meeting
                from django.contrib.auth.models import User
                try:
                    meeting = Meeting.objects.create(
                        title=title,
                        meeting_time=datetime_iso,
                        organizer=request.user,
                        meeting_type='internal'
                    )
                    added = []
                    for email in attendee_emails:
                        user = User.objects.filter(email=email).first()
                        if user:
                            meeting.attendees.add(user)
                            added.append(email)
                    meeting.save()
                    return f"Success! Meeting '{title}' created on {datetime_iso}. Attendees added: {', '.join(added) if added else 'None'}."
                except Exception as e:
                    return f"Error creating meeting: {str(e)}"

            tools = [execute_sql_query, create_task_tool, create_meeting_tool]
            
            result = self.try_start_chat(history, full_prompt, tools=tools)
            response_text = result.text
            
            estimated_tokens = len(full_prompt + response_text) // 4
            AIUsageLog.objects.create(
                company=request.user.company if hasattr(request.user, 'company') else None,
                user=request.user,
                agent=agent_type,
                tokens_used=estimated_tokens,
                cost_estimate=estimated_tokens * 0.00001
            )
            
            return {"response": response_text}
            
        except Exception as e:
            import traceback
            traceback.print_exc()
            return {"error": f"AI Engine Error: {str(e)}"}
