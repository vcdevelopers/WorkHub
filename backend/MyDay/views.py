from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from django.contrib.auth.models import User
from django.utils import timezone
from django.db.models import Q, Case, When, Value, IntegerField

from role_base_access.permissions import require_rbac_permission

from authentication.models import UserProfile
from Project.models import Project
from calendar_meeting.models import Meeting
from workspace.models import TeamActivity, QuickLink
from hr_requests.models import Approval

from authentication.serializers import UserProfileSerializer
from Project.serializers import TaskSerializer
from calendar_meeting.serializers import MeetingSerializer
from workspace.serializers import TeamActivitySerializer, QuickLinkSerializer
from hr_requests.serializers import ApprovalSerializer
from directory.models import Employee
from knowledge_base.models import Article
from boards.models import Board, Column, Card
from hr_requests.models import HRRequest
from core.utils import get_visible_users

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def dashboard(request):
    user = request.user

    today = timezone.now().date()

    # ── Current User Profile ─────────────────────────────────────────────────
    try:
        profile_data = dict(UserProfileSerializer(user.auth_profile).data)
    except Exception:
        profile_data = {
            "name": user.get_full_name() or user.username,
            "email": user.email,
            "role": "PM",
            "avatar_initials": (user.get_full_name() or user.username)[:2].upper(),
            "leave_balance": 0,
        }

    # Ensure the name is always the actual logged-in user's name, never someone else's
    if not profile_data.get("name") or profile_data["name"] in ("", None):
        profile_data["name"] = user.get_full_name() or user.username

    visible_users = get_visible_users(user)

    # ── Tasks: only the current user's assigned tasks ────────────────────────
    from Project.models import Task
    completed_statuses = ['done', 'completed', 'closed']
    tasks_qs = Task.objects.filter(Q(assigned_to=user) | Q(assignees=user)).select_related('project').distinct().annotate(
        is_done=Case(When(status__in=completed_statuses, then=Value(1)), default=Value(0), output_field=IntegerField())
    ).order_by('is_done', '-created_at')[:50]

    today_tasks_data = []
    for t in tasks_qs:
        today_tasks_data.append({
            "id": t.id,
            "title": t.title,
            "priority": getattr(t, 'priority', "P3"),
            "status": t.status or "pending",
            "project": t.project.name if t.project else "My Tasks",
            "due_date": t.due_date.isoformat() if t.due_date else None,
        })

    # ── Delegated Tasks: tasks created by user but assigned to someone else ──
    delegated_qs = Task.objects.filter(created_by=user).exclude(Q(assigned_to=user) | Q(assignees=user)).select_related('project', 'assigned_to').prefetch_related('assignees').distinct().annotate(
        is_done=Case(When(status__in=completed_statuses, then=Value(1)), default=Value(0), output_field=IntegerField())
    ).order_by('is_done', '-created_at')[:20]
    delegated_tasks_data = []
    for t in delegated_qs:
        assignees_names = [a.get_full_name() or a.username for a in t.assignees.all()]
        if assignees_names:
            assignee_name = ", ".join(assignees_names)
        else:
            assignee_name = t.assigned_to.get_full_name() or t.assigned_to.username if t.assigned_to else "Unassigned"
            
        delegated_tasks_data.append({
            "id": t.id,
            "title": t.title,
            "status": t.status or "pending",
            "assignee": assignee_name,
            "due_date": t.due_date.isoformat() if t.due_date else None,
        })

    # ── Merge Boards Cards ───────────────────────────────────────────────────
    cards_qs = Card.objects.filter(assignee=user).select_related('column__board').annotate(
        is_done=Case(When(status__in=completed_statuses, then=Value(1)), default=Value(0), output_field=IntegerField())
    ).order_by('is_done', '-created_at')[:20]
    for c in cards_qs:
        proj_name = "My Boards"
        if getattr(c, 'column', None) and getattr(c.column, 'board', None):
            proj_name = f"Board: {c.column.board.title}"
            
        today_tasks_data.append({
            "id": f"board_card_{c.id}",
            "title": c.title,
            "priority": getattr(c, 'priority', "P3") or "P3",
            "status": c.status or "pending",
            "project": proj_name,
            "due_date": c.due_date.isoformat() if c.due_date else None,
        })

    # Accurate pending tasks count: any task assigned to user that is NOT completed
    pending_tasks_count = Task.objects.filter(
        Q(assigned_to=user) | Q(assignees=user)
    ).exclude(status__in=completed_statuses).distinct().count()
    pending_tasks_count += Card.objects.filter(
        assignee=user
    ).exclude(status__in=completed_statuses).distinct().count()

    # ── Meetings: only meetings the current user is part of ──────────────────
    # Do NOT include meetings by other visible_users — that leaks data.
    meetings_qs = Meeting.objects.filter(
        Q(attendees=user) | Q(organizer=user),
        meeting_time__date__gte=today
    ).exclude(meeting_type='task').distinct().order_by('meeting_time')[:5]

    # ── Team Activity: scoped to visible users in the same org ───────────────
    # This is intentionally shared (like a social feed) — shows what teammates did.
    activity_qs = TeamActivity.objects.filter(user__in=visible_users).select_related('user').order_by('-created_at')[:5]

    # ── Pending Approvals: only approvals where THIS user is the approver ────
    approvals_qs = Approval.objects.filter(approver=user, status='pending').select_related('requester')

    # ── HR Requests: only show to managers / admins / superusers ────────────
    auth_profile = getattr(user, 'auth_profile', None)
    user_role_rel = getattr(auth_profile, 'role_relationship', None)
    is_admin_or_manager = (
        user.is_superuser
        or user.is_staff
        or (user_role_rel and user_role_rel.name.lower() in ('admin', 'org_admin', 'site_admin', 'hr', 'manager'))
        if auth_profile and user_role_rel
        else user.is_superuser or user.is_staff
    )

    hr_approvals_data = []
    if is_admin_or_manager:
        if user.is_superuser or user.is_staff:
            hr_requests_qs = HRRequest.objects.filter(status='pending').select_related('user')
        else:
            # Only show HR requests from users in their visible scope
            hr_requests_qs = HRRequest.objects.filter(
                user__in=visible_users, status='pending'
            ).exclude(user=user).select_related('user')

        for hr in hr_requests_qs:
            requester_name = hr.user.get_full_name() or hr.user.username if hr.user else "Unknown User"
            hr_approvals_data.append({
                "id": f"hr_{hr.id}",
                "type": hr.type,
                "requester": requester_name,
                "detail": hr.detail or hr.title,
                "status": hr.status,
            })

    combined_approvals = ApprovalSerializer(approvals_qs, many=True).data + hr_approvals_data

    quick_links_qs = QuickLink.objects.filter(user=user)

    # Calculate Unread Messages
    unread_messages_count = 0
    try:
        from chat.models import Channel, Message, UserChannelState
        user_channels = Channel.objects.filter(members=user)
        for channel in user_channels:
            state = UserChannelState.objects.filter(user=user, channel=channel).first()
            if state:
                unread_messages_count += Message.objects.filter(
                    channel=channel, 
                    timestamp__gt=state.last_read_timestamp
                ).exclude(user=user).count()
            else:
                unread_messages_count += Message.objects.filter(
                    channel=channel
                ).exclude(user=user).count()
    except Exception as e:
        pass

    leave_balance = getattr(getattr(user, 'profile', None), 'leave_balance', 0)
    summary = {
        "tasksDue": pending_tasks_count,
        "leaveBalance": leave_balance,
        "unreadMessages": unread_messages_count,
        "pendingApprovals": len(combined_approvals),
    }

    # Fetch Upcoming Birthdays
    upcoming_birthdays = []
    try:
        from directory.models import Employee
        # We can just fetch all employees with a date_of_birth, and sort them in Python since SQLite date math is hard.
        from datetime import date
        today_date = timezone.now().date()
        employees_with_dob = Employee.objects.filter(date_of_birth__isnull=False)
        
        for emp in employees_with_dob:
            dob = emp.date_of_birth
            # Calculate next birthday
            next_birthday = date(today_date.year, dob.month, dob.day)
            if next_birthday < today_date:
                # Birthday already passed this year, so it's next year
                next_birthday = date(today_date.year + 1, dob.month, dob.day)
                
            days_until = (next_birthday - today_date).days
            if days_until <= 30:
                upcoming_birthdays.append({
                    "id": emp.id,
                    "name": emp.name,
                    "date": next_birthday.isoformat(),
                    "days_until": days_until,
                    "avatar": emp.photo.url if getattr(emp, 'photo', None) else None
                })
                
        # Sort by closest birthday
        upcoming_birthdays.sort(key=lambda x: x["days_until"])
    except Exception as e:
        print("Error fetching birthdays:", e)
        pass

    return Response({
        "currentUser": profile_data,
        "summaryStats": summary,
        "todayTasks": today_tasks_data,
        "delegatedTasks": delegated_tasks_data,
        "upcomingMeetings": MeetingSerializer(meetings_qs, many=True).data,
        "teamActivity": TeamActivitySerializer(activity_qs, many=True).data,
        "pendingApprovals": combined_approvals,
        "quickLinks": QuickLinkSerializer(quick_links_qs, many=True).data,
        "upcomingBirthdays": upcoming_birthdays,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated])
@require_rbac_permission('/tasks/my-day')
def handle_approval(request, approval_id):
    try:
        approval = Approval.objects.get(id=approval_id)
    except Approval.DoesNotExist:
        return Response({"error": "Approval not found."}, status=404)

    if not request.user.is_superuser and approval.approver != request.user:
        return Response({"error": "You do not have permission to approve this request."}, status=403)

    action = request.data.get('action')
    if action not in ('approve', 'decline'):
        return Response({"error": "action must be 'approve' or 'decline'."}, status=400)

    approval.status = 'approved' if action == 'approve' else 'declined'
    approval.save()

    TeamActivity.objects.create(
        user=approval.approver,
        action=f"{'approved' if action == 'approve' else 'declined'} a {approval.approval_type} request from",
        target=approval.requester.get_full_name() or approval.requester.username,
    )

    return Response({"message": f"Request {approval.status} successfully.", "status": approval.status})

@api_view(['POST'])
@permission_classes([IsAuthenticated])
@require_rbac_permission('/tasks/my-day')
def create_task(request):
    user = request.user
        
    from core.concurrency import robust_db_write
    def _create_card_op():
        board, _ = Board.objects.get_or_create(
            title="My Board",
            owner=user,
            defaults={'template_type': 'personal'}
        )
        column, _ = Column.objects.get_or_create(
            board=board,
            title="Todo",
            defaults={'order': 0, 'color': 'bg-primary'}
        )
        return Card.objects.create(
            title=request.data.get('title', 'Untitled Task'),
            priority=request.data.get('priority', 'P3'),
            status=request.data.get('status', 'pending'),
            column=column,
            assignee=user,
            created_by=user,
            due_date=timezone.now().date()
        )

    try:
        card = robust_db_write(_create_card_op)
        return Response({"message": "Task created", "task_id": card.id})
    except Exception as e:
        return Response({"error": str(e)}, status=400)

@api_view(['POST', 'PATCH'])
@permission_classes([IsAuthenticated])
@require_rbac_permission('/tasks/my-day')
def toggle_task(request, task_id):
    try:
        card = Card.objects.get(id=task_id)
        old_status = card.status
        new_status = request.data.get('status')
        if new_status:
            card.status = new_status
        else:
            card.status = 'done' if card.status != 'done' else 'pending'
        
        from core.concurrency import robust_db_write
        def _toggle_op():
            card.save()

            # Update Points System
            if old_status != 'done' and card.status == 'done':
                from hr_requests.models import LeaderboardEntry
                user = card.assignee or card.created_by
                if user:
                    try:
                        entry, _ = LeaderboardEntry.objects.get_or_create(user=user)
                        entry.points += 10
                        entry.level = (entry.points // 100) + 1
                        entry.save()
                    except Exception:
                        pass
            elif old_status == 'done' and card.status != 'done':
                from hr_requests.models import LeaderboardEntry
                user = card.assignee or card.created_by
                if user:
                    try:
                        entry, _ = LeaderboardEntry.objects.get_or_create(user=user)
                        entry.points = max(0, entry.points - 10)
                        entry.level = (entry.points // 100) + 1
                        entry.save()
                    except Exception:
                        pass

        robust_db_write(_toggle_op)
        return Response({"message": "Task status updated", "status": card.status})
    except Card.DoesNotExist:
        return Response({"error": "Task not found"}, status=404)

@api_view(['POST'])
@permission_classes([IsAuthenticated])
def add_quick_link(request):
    label = request.data.get('label')
    url = request.data.get('url')
    if not label or not url:
        return Response({"error": "Label and URL are required"}, status=400)
    
    # Simple order increment
    order = QuickLink.objects.filter(user=request.user).count()
    QuickLink.objects.create(
        user=request.user,
        label=label,
        url=url,
        order=order
    )
    return Response({"message": "Quick link added successfully"})

def get_ai_context_data(user):
    today = timezone.now().date()
    completed_statuses = ['done', 'completed', 'closed']
    
    # 1. Tasks Context (Tasks assigned to current user)
    from Project.models import Task, Project
    tasks_qs = Task.objects.filter(
        Q(assigned_to=user) | Q(assignees=user)
    ).select_related('project', 'assigned_to').distinct().order_by('-created_at')[:100]
    
    tasks_data = []
    for t in tasks_qs:
        tasks_data.append({
            "id": t.id,
            "title": t.title,
            "priority": getattr(t, 'priority', "P3") or "P3",
            "status": t.status or "pending",
            "due": str(t.due_date) if t.due_date else None,
            "project": t.project.name if t.project else "General",
            "assigned_to": t.assigned_to.get_full_name() or t.assigned_to.username if t.assigned_to else "Me",
            "is_mine": True
        })
    
    # 2. Boards Cards assigned to user
    cards_qs = Card.objects.filter(assignee=user).select_related('column__board').order_by('-created_at')[:50]
    for c in cards_qs:
        proj_name = f"Board: {c.column.board.title}" if getattr(c, 'column', None) and getattr(c.column, 'board', None) else "My Boards"
        tasks_data.append({
            "id": f"board_card_{c.id}",
            "title": c.title,
            "priority": getattr(c, 'priority', "P3") or "P3",
            "status": c.status or "pending",
            "due": str(c.due_date) if c.due_date else None,
            "project": proj_name,
            "assigned_to": user.get_full_name() or user.username,
            "is_mine": True
        })

    # 3. Delegated Tasks: created by user but assigned to others
    delegated_qs = Task.objects.filter(created_by=user).exclude(
        Q(assigned_to=user) | Q(assignees=user)
    ).select_related('project', 'assigned_to').distinct().order_by('-created_at')[:50]
    
    delegated_tasks_data = []
    for t in delegated_qs:
        assignee_name = t.assigned_to.get_full_name() or t.assigned_to.username if t.assigned_to else "Unassigned"
        delegated_tasks_data.append({
            "id": t.id,
            "title": t.title,
            "priority": getattr(t, 'priority', "P3") or "P3",
            "status": t.status or "pending",
            "due": str(t.due_date) if t.due_date else None,
            "project": t.project.name if t.project else "General",
            "assigned_to": assignee_name,
            "is_mine": False,
            "is_delegated": True
        })

    # Pre-calculated counts
    user_pending = [t for t in tasks_data if str(t.get('status', '')).lower().strip() not in completed_statuses]
    user_completed = [t for t in tasks_data if str(t.get('status', '')).lower().strip() in completed_statuses]
    delegated_pending = [t for t in delegated_tasks_data if str(t.get('status', '')).lower().strip() not in completed_statuses]

    # 4. Check if Admin/Manager and get Workspace Pending Tasks
    auth_profile = getattr(user, 'auth_profile', None)
    user_role_rel = getattr(auth_profile, 'role_relationship', None)
    is_admin = (
        user.is_superuser
        or user.is_staff
        or (user_role_rel and user_role_rel.name.lower() in ('admin', 'org_admin', 'site_admin', 'hr', 'manager'))
    )
    
    all_workspace_pending = []
    if is_admin:
        all_pending_qs = Task.objects.exclude(status__in=completed_statuses).select_related('project', 'assigned_to').order_by('-created_at')[:50]
        for t in all_pending_qs:
            assignee_name = t.assigned_to.get_full_name() or t.assigned_to.username if t.assigned_to else "Unassigned"
            all_workspace_pending.append({
                "id": t.id,
                "title": t.title,
                "priority": getattr(t, 'priority', "P3") or "P3",
                "status": t.status or "pending",
                "due": str(t.due_date) if t.due_date else None,
                "project": t.project.name if t.project else "General",
                "assigned_to": assignee_name,
            })

    # 5. Projects Context
    projects_qs = Project.objects.all()[:15]
    projects_data = [{
        "id": p.id,
        "name": p.name,
        "status": getattr(p, 'status', 'active'),
        "tasks_count": Task.objects.filter(project=p).count(),
        "pending_tasks_count": Task.objects.filter(project=p).exclude(status__in=completed_statuses).count()
    } for p in projects_qs]
    
    # 6. Calendar / Meetings Context (match dashboard logic)
    visible_users = get_visible_users(user)
    meetings_qs = Meeting.objects.filter(
        Q(attendees=user) | Q(organizer=user) | Q(organizer__in=visible_users),
        meeting_time__date__gte=today
    ).distinct().order_by('meeting_time')[:10]
    meetings_data = [{"title": m.title, "time": str(m.meeting_time), "duration": m.duration, "type": m.meeting_type} for m in meetings_qs]
    
    # 7. HR Context (Leave, Approvals, Directory)
    from hr_requests.models import HRRequest
    try:
        leave_balance = user.auth_profile.leave_balance
        user_role = user.auth_profile.get_role_display()
    except Exception:
        leave_balance = 0
        user_role = "EMP"

    hr_requests_qs = HRRequest.objects.filter(user=user, status='pending')
    hr_requests_data = [{"title": r.title, "type": r.type, "detail": r.detail, "status": r.status} for r in hr_requests_qs]
    
    employees_qs = Employee.objects.all()[:20]
    employees_data = [{"name": e.name, "role": e.role} for e in employees_qs]
    
    # 8. Leads / Boards Context (e.g. Sales Pipeline)
    cards_qs = Card.objects.filter(assignee__in=visible_users).select_related('column')[:20]
    leads_data = [{"title": c.title, "column": c.column.title} for c in cards_qs]
    
    # 9. Knowledge Base
    articles_qs = Article.objects.all()[:15]
    knowledge_data = [{"title": a.title, "excerpt": a.excerpt} for a in articles_qs]
    
    return {
        "currentUser": {
            "name": user.get_full_name() or user.username,
            "role": user_role,
            "is_admin": is_admin
        },
        "taskSummary": {
            "pendingCount": len(user_pending),
            "completedCount": len(user_completed),
            "totalAssigned": len(tasks_data),
            "delegatedPendingCount": len(delegated_pending),
            "workspacePendingCount": len(all_workspace_pending)
        },
        "tasks": tasks_data,
        "delegatedTasks": delegated_tasks_data,
        "workspacePendingTasks": all_workspace_pending,
        "projects": projects_data,
        "meetings": meetings_data,
        "hr": {
            "leaveBalance": leave_balance,
            "pendingApprovals": hr_requests_data,
            "employees": employees_data
        },
        "leads": leads_data,
        "knowledge": knowledge_data
    }

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def ai_context_view(request):
    data = get_ai_context_data(request.user)
    return Response(data)

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def admin_task_summary(request):
    user = request.user
    auth_profile = getattr(user, 'auth_profile', None)
    user_role_rel = getattr(auth_profile, 'role_relationship', None)
    is_admin = (
        user.is_superuser
        or user.is_staff
        or (user_role_rel and user_role_rel.name.lower() in ('admin', 'org_admin', 'site_admin', 'hr', 'manager'))
    )
    from django.db.models import Q
    from Project.models import Task
    from boards.models import Card

    task_qs = Task.objects.all()
    card_qs = Card.objects.all()

    from core.tenant import get_current_organization
    org = get_current_organization()
    is_super = user.is_superuser or (auth_profile and auth_profile.user_type == 'super_user')
    
    if not is_super and org:
        task_qs = task_qs.filter(organization=org)
        card_qs = card_qs.filter(organization=org)

    if not is_admin:
        assigned_q = Q(assigned_to=user) | Q(assignees=user)
        unassigned_q = Q(created_by=user) & Q(assigned_to__isnull=True) & Q(assignees__isnull=True)
        task_qs = task_qs.filter(assigned_q | unassigned_q)
        
        card_assigned_q = Q(assignee=user)
        card_unassigned_q = Q(created_by=user) & Q(assignee__isnull=True)
        card_qs = card_qs.filter(card_assigned_q | card_unassigned_q)

    created_by = request.GET.get('created_by')
    assigned_to = request.GET.get('assigned_to')
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    if created_by and created_by != 'all':
        task_qs = task_qs.filter(created_by_id=created_by)
        card_qs = card_qs.filter(created_by_id=created_by)
    
    if assigned_to and assigned_to != 'all':
        task_qs = task_qs.filter(Q(assigned_to_id=assigned_to) | Q(assignees__id=assigned_to))
        card_qs = card_qs.filter(assignee_id=assigned_to)

    if start_date:
        task_qs = task_qs.filter(created_at__date__gte=start_date)
        card_qs = card_qs.filter(created_at__date__gte=start_date)

    if end_date:
        task_qs = task_qs.filter(created_at__date__lte=end_date)
        card_qs = card_qs.filter(created_at__date__lte=end_date)

    task_qs = task_qs.distinct()
    card_qs = card_qs.distinct()

    def map_status(s):
        s = (s or 'pending').lower()
        if s in ('done', 'completed'): return 'completed'
        if s in ('in_progress', 'in-progress'): return 'in_progress'
        if s in ('blocked', 'delayed', 'on_hold'): return 'blocked'
        return 'open'

    completed = 0
    in_progress = 0
    blocked = 0
    open_tasks = 0

    for t in task_qs:
        s = map_status(t.status)
        if s == 'completed': completed += 1
        elif s == 'in_progress': in_progress += 1
        elif s == 'blocked': blocked += 1
        else: open_tasks += 1

    for c in card_qs:
        s = map_status(c.status)
        if s == 'completed': completed += 1
        elif s == 'in_progress': in_progress += 1
        elif s == 'blocked': blocked += 1
        else: open_tasks += 1

    total = completed + in_progress + blocked + open_tasks

    return Response({
        "totalTasks": total,
        "completed": completed,
        "inProgress": in_progress,
        "blocked": blocked,
        "open": open_tasks
    })

@api_view(['GET'])
@permission_classes([IsAuthenticated])
def user_task_graph(request, user_id):
    user = request.user
    auth_profile = getattr(user, 'auth_profile', None)
    user_role_rel = getattr(auth_profile, 'role_relationship', None)
    is_admin = (
        user.is_superuser
        or user.is_staff
        or (user_role_rel and user_role_rel.name.lower() in ('admin', 'org_admin', 'site_admin', 'hr', 'manager'))
    )
    if not is_admin:
        return Response({"error": "Unauthorized"}, status=403)

    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')

    from django.db.models import Q
    from Project.models import Task
    from boards.models import Card

    task_qs = Task.objects.filter(Q(assigned_to_id=user_id) | Q(assignees__id=user_id))
    card_qs = Card.objects.filter(assignee_id=user_id)

    if start_date:
        task_qs = task_qs.filter(created_at__date__gte=start_date)
        card_qs = card_qs.filter(created_at__date__gte=start_date)

    if end_date:
        task_qs = task_qs.filter(created_at__date__lte=end_date)
        card_qs = card_qs.filter(created_at__date__lte=end_date)

    task_qs = task_qs.distinct()
    card_qs = card_qs.distinct()

    def map_status(s):
        s = (s or 'pending').lower()
        if s in ('done', 'completed'): return 'completed'
        if s in ('in_progress', 'in-progress'): return 'in_progress'
        return 'open'

    completed = 0
    in_progress = 0
    open_tasks = 0

    for t in task_qs:
        s = map_status(t.status)
        if s == 'completed': completed += 1
        elif s == 'in_progress': in_progress += 1
        else: open_tasks += 1

    for c in card_qs:
        s = map_status(c.status)
        if s == 'completed': completed += 1
        elif s == 'in_progress': in_progress += 1
        else: open_tasks += 1

    return Response({
        "completed": completed,
        "in_progress": in_progress,
        "open": open_tasks
    })