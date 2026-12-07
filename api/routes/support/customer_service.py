
import asyncio
import os
import re
import json
from typing import List, Dict, Optional
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException, Depends, WebSocket, WebSocketDisconnect, Cookie, Header, BackgroundTasks
from sqlalchemy.orm import Session
from jose import jwt, JWTError
from pydantic import BaseModel

from livekit.api import AccessToken, VideoGrants

from api.routes.auth.login import SECRET_KEY, ALGORITHM, get_current_user
from database.pg_connections import get_db
from database.pg_models import User, Ticket, TicketMessage, TicketCreate, MessageCreate, TicketResponse, MessageResponse, UserNotification
from api.routes.support.ai_support import (
    LAVOO_KNOWLEDGE_BASE,
    _classify_support_sensitivity,
    async_process_ticket_support_ai,
)


def get_current_user_optional(
    authorization: Optional[str] = Header(None),
    access_token_cookie: Optional[str] = Cookie(None),
    db: Session = Depends(get_db),
) -> Optional[User]:
    """
    Best-effort version of get_current_user defined directly in customer_service
    to avoid circular import cycles during application startup.
    """
    if not authorization and not access_token_cookie:
        return None
    try:
        return get_current_user(
            authorization=authorization,
            access_token_cookie=access_token_cookie,
            db=db,
        )
    except HTTPException:
        return None

router = APIRouter(prefix="/customer-service", tags=["customer-service"])

class NotificationManager:
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}

    async def connect(self, user_id: int, websocket: WebSocket):
        await websocket.accept()
        if user_id not in self.active_connections:
            self.active_connections[user_id] = []
        self.active_connections[user_id].append(websocket)

    def disconnect(self, user_id: int, websocket: WebSocket):
        if user_id in self.active_connections:
            if websocket in self.active_connections[user_id]:
                self.active_connections[user_id].remove(websocket)
            if not self.active_connections[user_id]:
                del self.active_connections[user_id]

    async def send_personal_message(self, message: str, user_id: int):
        if user_id in self.active_connections:
            for connection in self.active_connections[user_id]:
                try:
                    await connection.send_text(message)
                except:
                    pass

notification_manager = NotificationManager()

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast(self, message: str):
        for connection in self.active_connections:
            try:
                await connection.send_text(message)
            except:
                pass

manager = ConnectionManager()

@router.websocket("/ws/admin/reports")
async def websocket_endpoint(websocket: WebSocket):
    await manager.connect(websocket)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        manager.disconnect(websocket)


@router.websocket("/ws/notifications")
async def notification_endpoint(websocket: WebSocket):
    """
    WebSocket endpoint for real-time notifications.
    Uses a local session context for auth to avoid holding DB connections open.
    """
    # ALWAYS accept first to avoid "closed before established" errors
    await websocket.accept()
    
    # Authenticate via Cookie or Query Param
    token = websocket.cookies.get("access_token")
    if not token:
        token = websocket.query_params.get("token")
    
    if not token:
        print("WS Auth Fail: No token provided")
        await websocket.close(code=1008)
        return

    # Handle 'Bearer ' prefix just in case
    if token.startswith("Bearer "):
        token = token.replace("Bearer ", "")

    from database.pg_connections import SessionLocal

    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
        email = payload.get("sub")
        if not email:
            print("WS Auth Fail: No sub in payload")
            await websocket.close(code=1008)
            return
        
        # Use a short-lived session for authentication
        with SessionLocal() as session:
            user = session.query(User).filter(User.email == email).first()
            if not user:
                print(f"WS Auth Fail: User {email} not found")
                await websocket.close(code=1008)
                return
            user_id = user.id

        # Now connect to manager (note: managerial handshake already accepted)
        # We need a tailored way to add to active_connections since we already accepted
        if user_id not in notification_manager.active_connections:
            notification_manager.active_connections[user_id] = []
        notification_manager.active_connections[user_id].append(websocket)
        
        print(f"✓ Notifications WS established for user {user_id}")
        try:
            while True:
                # Receive messages but ignore them (keeps connection alive)
                await websocket.receive_text()
        except WebSocketDisconnect:
            notification_manager.disconnect(user_id, websocket)

    except Exception as e:
        print(f"WebSocket auth error: {e}")
        try:
            await websocket.close(code=1008)
        except:
            pass

def extract_user_id(current_user):
    """Helper function to extract user_id from current_user"""
    if isinstance(current_user, dict):
        if "user" in current_user:
            user_data = current_user
            if isinstance(user_data, dict):
                return user_data.get("id") or user_data.get("user_id")
            elif hasattr(user_data, 'id'):
                return user_data.id
            else:
                return user_data
        else:
            return current_user.get("id") or current_user.get("user_id") or current_user.get("sub")
    else:
        return current_user.id

def serialize_dt(dt) -> Optional[str]:
    """Serializes datetime ensuring UTC ISO-8601 string formatting with timezone marker"""
    if not dt:
        return None
    if isinstance(dt, str):
        return dt if dt.endswith("Z") or ("+" in dt) else f"{dt}Z"
    if hasattr(dt, "tzinfo") and dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()

# USER ENDPOINTS

@router.post("/tickets")
@router.post("/tickets/create")
async def create_ticket(
    ticket_data: TicketCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    print(f"Current user: {current_user}")
    print(f"User ID: {extract_user_id(current_user)}")
    """
    Create a new support ticket
    """
    try:
        user_id = extract_user_id(current_user)
        
        if not ticket_data.issue.strip():
            raise HTTPException(status_code=400, detail="Issue description is required")
        
        # Create ticket
        new_ticket = Ticket(
            user_id=user_id,
            issue=ticket_data.issue.strip(),
            category=ticket_data.category,
            status="open",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc)
        )
        
        db.add(new_ticket)
        db.commit()
        db.refresh(new_ticket)
        
        # Create initial message from user
        initial_message = TicketMessage(
            ticket_id=new_ticket.id,
            sender_id=user_id,
            sender_role="user",
            message=ticket_data.issue.strip(),
            is_read=False,  # Unread by Admin
            created_at=datetime.now(timezone.utc)
        )
        
        db.add(initial_message)
        db.commit()
        
        # Schedule AI Support Copilot worker in background
        background_tasks.add_task(async_process_ticket_support_ai, new_ticket.id)
        
        return {
            "message": "Ticket created successfully",
            "ticket_id": new_ticket.id
        }
        
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error creating ticket: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))

@router.get("/tickets")
@router.get("/tickets/my-tickets")
async def get_my_tickets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get all tickets for the current user with unread message counts
    """
    try:
        user_id = extract_user_id(current_user)
        
        tickets = db.query(Ticket).filter(
            Ticket.user_id == user_id
        ).order_by(Ticket.updated_at.desc()).all()
        
        result = []
        for ticket in tickets:
            # Get unread message count (messages from admin that user hasn't read)
            unread_count = db.query(TicketMessage).filter(
                TicketMessage.ticket_id == ticket.id,
                TicketMessage.sender_role == "admin",
                TicketMessage.is_read == False
            ).count()
            
            # Get last message
            last_message = db.query(TicketMessage).filter(
                TicketMessage.ticket_id == ticket.id
            ).order_by(TicketMessage.created_at.desc()).first()
            
            result.append({
                "id": ticket.id,
                "user_id": ticket.user_id,
                "issue": ticket.issue,
                "category": ticket.category,
                "status": ticket.status,
                "created_at": serialize_dt(ticket.created_at),
                "updated_at": serialize_dt(ticket.updated_at),
                "unread_count": unread_count,
                "last_message": last_message.message if last_message else None,
                "last_message_at": serialize_dt(last_message.created_at) if last_message else None
            })
        
        return {"tickets": result}
        
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/tickets/{ticket_id}/messages")
async def get_ticket_messages( ticket_id: int, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """
    Get all messages for a specific ticket
    """
    try:
        user_id = extract_user_id(current_user)
        print(f"Loading messages for ticket {ticket_id}, user {user_id}")  # Debug log
        
        # Check if user is admin (allow access) or ticket owner
        user = db.query(User).filter(User.id == user_id).first()
        is_admin = user and user.is_admin

        # Verify ticket belongs to user OR user is admin
        query = db.query(Ticket).filter(Ticket.id == ticket_id)
        if not is_admin:
            query = query.filter(Ticket.user_id == user_id)
        
        ticket = query.first()
        
        if not ticket:
            print(f"Ticket {ticket_id} not found for user {user_id}")  # Debug log
            raise HTTPException(status_code=404, detail="Ticket not found")
        
        # Get all messages
        messages = db.query(TicketMessage).filter(
            TicketMessage.ticket_id == ticket_id
        ).order_by(TicketMessage.created_at.asc()).all()
        
        print(f"Found {len(messages)} messages")  # Debug log
        
        # Mark admin messages as read
        try:
            for message in messages:
                if message.sender_role == "admin" and not message.is_read:
                    message.is_read = True
                    print(f"Marking message {message.id} as read")  # Debug log
            
            db.commit()
        except Exception as e:
            print(f"Error marking messages as read: {str(e)}")  # Debug log
            db.rollback()
            # Don't fail the request if we can't mark as read
        
        # Format messages with sender info
        result = []
        for msg in messages:
            try:
                if msg.sender_role in ["admin", "system"]:
                    sender_name = "Lavoo Admin"
                else:
                    sender = db.query(User).filter(User.id == msg.sender_id).first()
                    if sender:
                        sender_name = (
                            getattr(sender, 'full_name', None) or 
                            getattr(sender, 'name', None) or 
                            getattr(sender, 'email', 'User')
                        )
                    else:
                        sender_name = "User"
                
                result.append({
                    "id": msg.id,
                    "ticket_id": msg.ticket_id,
                    "sender_id": msg.sender_id,
                    "sender_name": sender_name,
                    "sender_role": msg.sender_role,
                    "message": msg.message,
                    "is_read": msg.is_read,
                    "created_at": serialize_dt(msg.created_at)
                })
            except Exception as e:
                print(f"Error formatting message {msg.id}: {str(e)}")  # Debug log
                # Skip malformed messages
                continue
        
        return {
            "ticket": {
                "id": ticket.id,
                "issue": ticket.issue,
                "status": ticket.status,
                "created_at": serialize_dt(ticket.created_at)
            },
            "messages": result
        }
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error in get_ticket_messages: {str(e)}")  # Debug log
        import traceback
        traceback.print_exc()  # Print full traceback
        raise HTTPException(status_code=400, detail=f"Error loading messages: {str(e)}")


@router.post("/tickets/{ticket_id}/reply")
async def reply_to_ticket(
    ticket_id: int, 
    message_data: MessageCreate,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    User replies to a ticket
    """
    try:
        user_id = extract_user_id(current_user)
        
        # Verify ticket belongs to user
        ticket = db.query(Ticket).filter(
            Ticket.id == ticket_id,
            Ticket.user_id == user_id
        ).first()
        
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        
        if not message_data.message.strip():
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        
        # Get user info
        user = db.query(User).filter(User.id == user_id).first()
        user_name = user.name if user and hasattr(user, 'name') else "User"
        
        # Create message
        new_message = TicketMessage(
            ticket_id=ticket_id,
            sender_id=user_id,
            sender_role="user",
            message=message_data.message.strip(),
            is_read=False,
            created_at=datetime.now(timezone.utc)
        )
        
        db.add(new_message)
        
        # Update ticket status to in_progress if it was resolved/closed
        if ticket.status in ["resolved", "closed"]:
            ticket.status = "in_progress"
        
        ticket.updated_at = datetime.now(timezone.utc)
        
        db.commit()
        db.refresh(new_message)
        
        # Schedule AI Support Copilot worker in background for user reply
        background_tasks.add_task(async_process_ticket_support_ai, ticket_id)
        
        # Notify Admins via WebSocket
        await manager.broadcast(
            json.dumps({
                "type": "new_message",
                "payload": {
                    "id": new_message.id,
                    "user_id": user_id,
                    "ticket_id": ticket_id,
                    "sender_role": "user",
                    "sender_name": user_name,
                    "content": new_message.message,
                    "created_at": serialize_dt(new_message.created_at)
                }
            })
        )
        
        return {"message": "Reply sent successfully", "message_id": new_message.id}
        
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error in reply_to_ticket: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/tickets/{ticket_id}/resolve")
async def user_resolve_ticket(
    ticket_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    User marks their ticket as resolved
    """
    try:
        user_id = extract_user_id(current_user)
        ticket = db.query(Ticket).filter(
            Ticket.id == ticket_id,
            Ticket.user_id == user_id
        ).first()
        
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
            
        ticket.status = "resolved"
        ticket.updated_at = datetime.now(timezone.utc)
        
        system_msg = TicketMessage(
            ticket_id=ticket.id,
            sender_id=user_id,
            sender_role="system",
            message="Ticket marked as resolved by user",
            is_read=True,
            created_at=datetime.now(timezone.utc)
        )
        db.add(system_msg)
        db.commit()
        return {"success": True, "status": "resolved", "message": "Ticket marked as resolved"}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/tickets/{ticket_id}/reopen")
async def user_reopen_ticket(
    ticket_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    User reopens their ticket
    """
    try:
        user_id = extract_user_id(current_user)
        ticket = db.query(Ticket).filter(
            Ticket.id == ticket_id,
            Ticket.user_id == user_id
        ).first()
        
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
            
        ticket.status = "open"
        ticket.updated_at = datetime.now(timezone.utc)
        
        system_msg = TicketMessage(
            ticket_id=ticket.id,
            sender_id=user_id,
            sender_role="system",
            message="Ticket reopened by user",
            is_read=False,
            created_at=datetime.now(timezone.utc)
        )
        db.add(system_msg)
        db.commit()
        return {"success": True, "status": "open", "message": "Ticket reopened"}
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


# ADMIN ENDPOINTS

@router.get("/admin/tickets")
async def get_all_tickets(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    status: Optional[str] = None
):
    """
    Get all tickets (admin only)
    """
    try:
        user_id = extract_user_id(current_user)
        
        # Check if user is admin
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        
        # Query tickets
        query = db.query(Ticket)
        if status:
            query = query.filter(Ticket.status == status)
        
        tickets = query.order_by(Ticket.updated_at.desc()).all()
        
        result = []
        for ticket in tickets:
            # Get user info
            ticket_user = db.query(User).filter(User.id == ticket.user_id).first()
            
            # Get unread message count (messages from user that admin hasn't read)
            unread_count = db.query(TicketMessage).filter(
                TicketMessage.ticket_id == ticket.id,
                TicketMessage.sender_role == "user",
                TicketMessage.is_read == False
            ).count()
            
            # Get last message
            last_message = db.query(TicketMessage).filter(
                TicketMessage.ticket_id == ticket.id
            ).order_by(TicketMessage.created_at.desc()).first()
            
            result.append({
                "id": ticket.id,
                "user_id": ticket.user_id,
                "user_name": ticket_user.name if ticket_user else "Unknown",
                "user_email": ticket_user.email if ticket_user else "Unknown",
                "issue": ticket.issue,
                "category": ticket.category,
                "status": ticket.status,
                "created_at": serialize_dt(ticket.created_at),
                "updated_at": serialize_dt(ticket.updated_at),
                "unread_count": unread_count,
                "last_message": last_message.message if last_message else None,
                "last_message_at": serialize_dt(last_message.created_at) if last_message else None
            })
        
        return {"tickets": result}
        
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.post("/admin/tickets/{ticket_id}/reply")
async def admin_reply_to_ticket(
    ticket_id: int,
    message_data: MessageCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Admin replies to a ticket
    """
    try:
        user_id = extract_user_id(current_user)
        
        # Check if user is admin
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        
        # Verify ticket exists
        ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        
        if not message_data.message.strip():
            raise HTTPException(status_code=400, detail="Message cannot be empty")
        
        # Create message
        new_message = TicketMessage(
            ticket_id=ticket_id,
            sender_id=user_id,
            sender_role="admin",
            message=message_data.message.strip(),
            is_read=False,
            created_at=datetime.now(timezone.utc)
        )
        
        db.add(new_message)
        
        # Update ticket status to in_progress if it's open or resolved
        if ticket.status in ["open", "resolved"]:
            ticket.status = "in_progress"
        
        ticket.updated_at = datetime.now(timezone.utc)
        
        db.commit()
        db.refresh(new_message)
        
        # Get sender name for WebSocket notification
        sender_name = user.name if hasattr(user, 'name') else "Admin"
        
        # Prepare message data as dict for proper JSON serialization
        message_payload = {
            "id": new_message.id,
            "ticket_id": ticket_id,
            "sender_role": "admin",
            "sender_name": sender_name,
            "message": new_message.message,
            "created_at": new_message.created_at.isoformat()
        }
        
        # Notify user via WebSocket
        await notification_manager.send_personal_message(
            json.dumps({
                "type": "new_message",
                "message": message_payload
            }),
            ticket.user_id
        )
        
        # Notify other admins (NOT the sender)
        try:
            await manager.broadcast(
                json.dumps({
                    "type": "admin_message_sent",
                    "message": {
                        **message_payload,
                        "user_id": ticket.user_id
                    },
                    "sender_id": user_id
                })
            )
        except Exception:
            pass

        # Create in-app notification for the user
        try:
            from api.services.notification_service import NotificationService
            NotificationService.create_notification(
                db=db,
                user_id=ticket.user_id,
                type="support_reply",
                title="🎧 Lavoo Support Team replied",
                message=f"Our support team replied to your ticket: '{(ticket.issue or 'Support Request')[:45]}'",
                link=f"/l/customer-service?ticketId={ticket.id}",
            )
        except Exception as notif_err:
            print(f"Failed to record UserNotification for support reply: {notif_err}")

        return {"message": "Reply sent successfully", "message_id": new_message.id}
        
    except HTTPException:
        db.rollback()
        raise
    except Exception as e:
        db.rollback()
        print(f"Error in admin_reply_to_ticket: {str(e)}")
        raise HTTPException(status_code=400, detail=str(e))


@router.patch("/admin/tickets/{ticket_id}/status")
async def update_ticket_status(
    ticket_id: int,
    status: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Update ticket status (admin only)
    """
    try:
        user_id = extract_user_id(current_user)
        
        # Check if user is admin
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required")
        
        # Validate status
        valid_statuses = ["open", "in_progress", "resolved", "closed"]
        if status not in valid_statuses:
            raise HTTPException(status_code=400, detail=f"Invalid status. Must be one of: {', '.join(valid_statuses)}")
        
        # Update ticket
        ticket = db.query(Ticket).filter(Ticket.id == ticket_id).first()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        
        ticket.status = status
        ticket.updated_at = datetime.now(timezone.utc)
        
        # If status is resolved, add a system message
        if status == "resolved":
            system_msg = TicketMessage(
                ticket_id=ticket.id,
                sender_id=user_id, # Admin ID
                sender_role="system",
                message="Ticket Resolved",
                is_read=True, 
                created_at=datetime.now(timezone.utc)
            )
            db.add(system_msg)
            
        db.commit()
        
        return {"message": f"Ticket status updated to {status}"}
        
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/admin/conversations")
async def get_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get all conversations grouped by user (Admin view)
    Sort by: 
    1. Unread count > 0 (New Messages) DESC
    2. Last message timestamp DESC
    """
    try:
        user_id = extract_user_id(current_user)
        # Check admin
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_admin:
             raise HTTPException(status_code=403, detail="Admin access required")
             
        # Get users who have tickets
        # Efficient way: Query distinct user_ids from Ticket
        ticket_users = db.query(Ticket.user_id).distinct().all()
        # Use set to ensure absolute uniqueness (though distinct should handle it)
        user_ids = list(set([t[0] for t in ticket_users if t[0] is not None]))
        
        results = []
        for uid in user_ids:
            u = db.query(User).filter(User.id == uid).first()
            if not u: continue
            
            # Get all tickets for this user
            user_tickets = db.query(Ticket).filter(Ticket.user_id == uid).all()
            ticket_ids = [t.id for t in user_tickets]
            
            if not ticket_ids: continue
            
            # Count unread messages (from user, not read by admin)
            unread_count = db.query(TicketMessage).filter(
                TicketMessage.ticket_id.in_(ticket_ids),
                TicketMessage.sender_role == 'user',
                TicketMessage.is_read == False
            ).count()
            
            # Get last message
            last_msg = db.query(TicketMessage).filter(
                TicketMessage.ticket_id.in_(ticket_ids)
            ).order_by(TicketMessage.created_at.desc()).first()
            
            # Determine status based on LAST ticket status, not just unread count
            # Find the most recently updated ticket for this user
            latest_ticket = db.query(Ticket).filter(Ticket.user_id == uid)\
                .order_by(Ticket.updated_at.desc()).first()
            
            ticket_status = latest_ticket.status if latest_ticket else "closed"

            # Logic:
            # - If unread_count > 0: "active" (New Messages)
            # - If unread_count == 0:
            #    - If ticket_status is resolved: "resolved"
            #    - Else: "caught_up"
            
            final_status = "active" if unread_count > 0 else ("resolved" if ticket_status == 'resolved' else "caught_up")

            # FIXED: Only append once with all the data
            results.append({
                "user_id": u.id,
                "user_name": u.name,
                "user_email": u.email,
                "unread_count": unread_count,
                "last_message": last_msg.message if last_msg else None,
                "last_message_at": last_msg.created_at.isoformat() if last_msg else None,
                "status": final_status
            })
            
        # Sort keys: 
        # 1. Unread > 0 (Primary) - Boolean sort (False=0, True=1). We want True first, so reverse.
        # 2. Last message time (Secondary)
        results.sort(key=lambda x: (x['unread_count'] > 0, x['last_message_at'] or ""), reverse=True)
        
        return {"conversations": results}
        
    except Exception as e:
        print(f"Error getting conversations: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/admin/users/{target_user_id}/messages")
async def get_user_messages(
    target_user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get combined message history for a user across all tickets
    """
    try:
         # Check admin
        user = db.query(User).filter(User.id == extract_user_id(current_user)).first()
        if not user or not user.is_admin:
             raise HTTPException(status_code=403, detail="Admin access required")
             
        # Get all tickets
        tickets = db.query(Ticket).filter(Ticket.user_id == target_user_id).all()
        ticket_ids = [t.id for t in tickets]
        
        if not ticket_ids:
            return {"messages": []}
            
        # Get all messages
        messages = db.query(TicketMessage).filter(
            TicketMessage.ticket_id.in_(ticket_ids)
        ).order_by(TicketMessage.created_at.asc()).all()
        
        # Mark user messages as read
        try:
            for msg in messages:
                if msg.sender_role == 'user' and not msg.is_read:
                    msg.is_read = True
            db.commit()
        except:
            db.rollback()
            
        result = []
        for msg in messages:
            result.append({
                "id": msg.id,
                "sender_role": msg.sender_role,
                "message": msg.message,
                "created_at": msg.created_at.isoformat(),
                "ticket_id": msg.ticket_id
            })
            
        return {"messages": result}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/tickets/unread-count")
async def get_user_unread_count(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get count of unread messages for the current user
    """
    try:
        user_id = extract_user_id(current_user)
        
        # Get user's tickets
        user_tickets = db.query(Ticket).filter(Ticket.user_id == user_id).all()
        ticket_ids = [t.id for t in user_tickets]
        
        if not ticket_ids:
            return {"count": 0}
            
        # Count unread messages (from admin, not read)
        count = db.query(TicketMessage).filter(
            TicketMessage.ticket_id.in_(ticket_ids),
            TicketMessage.sender_role == 'admin',
            TicketMessage.is_read == False
        ).count()
        
        return {"count": count}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/admin/unread-count")
async def get_admin_unread_count(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Get count of users with unread messages (Admin sidebar badge)
    """
    try:
        # Check admin
        user = db.query(User).filter(User.id == extract_user_id(current_user)).first()
        if not user or not user.is_admin:
             raise HTTPException(status_code=403, detail="Admin access required")
             
        # Count messages from users that are unread
        # We want the number of *tickets* or *users* that need attention?
        # Usually notifications show "N new messages".
        # But the sidebar badge usually shows "N users have messaged" or "N total unread msgs".
        # Let's count total unread messages from users.
        
        count = db.query(TicketMessage).filter(
            TicketMessage.sender_role == 'user',
            TicketMessage.is_read == False
        ).count()
        
        # Also could return breakdown if needed later
        return {"count": count}
        
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/admin/users/{target_user_id}/resolve_all")
async def resolve_all_user_tickets(
    target_user_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Mark all open tickets for a user as resolved and create a persistent system message
    """
    try:
        # Check admin
        user_id = extract_user_id(current_user)
        user = db.query(User).filter(User.id == user_id).first()
        if not user or not user.is_admin:
            raise HTTPException(status_code=403, detail="Admin access required")
            
        # Get all open/in_progress tickets
        tickets = db.query(Ticket).filter(
            Ticket.user_id == target_user_id,
            Ticket.status.in_(['open', 'in_progress'])
        ).all()
        
        count = 0
        system_messages = []
        
        for ticket in tickets:
            ticket.status = 'resolved'
            ticket.updated_at = datetime.now(timezone.utc)
            count += 1
            
            # Create a PERSISTENT system message for each resolved ticket
            system_message = TicketMessage(
                ticket_id=ticket.id,
                sender_id=user_id,
                sender_role="system",
                message="Ticket Resolved",
                is_read=True,
                created_at=datetime.now(timezone.utc)
            )
            db.add(system_message)
            system_messages.append((ticket.id, system_message))
            
        db.commit()
        
        # Refresh all system messages and notify via WebSocket
        for ticket_id, sys_msg in system_messages:
            db.refresh(sys_msg)
            
            await manager.broadcast(
                json.dumps({
                    "type": "ticket_resolved",
                    "payload": {
                        "user_id": target_user_id,
                        "ticket_id": ticket_id,
                        "message": {
                            "id": sys_msg.id,
                            "sender_role": "system",
                            "message": "Ticket Resolved",
                            "created_at": sys_msg.created_at.isoformat(),
                            "ticket_id": ticket_id
                        }
                    }
                })
            )
        
        return {"message": f"Resolved {count} tickets", "count": count}
        
    except Exception as e:
        db.rollback()
        print(f"Error in resolve_all_user_tickets: {str(e)}")
        raise HTTPException(status_code=500, detail=str(e))


# ── Voice Support Endpoints (Browser Voice Chat + Optional LiveKit Token) ──────

class VoiceTokenRequest(BaseModel):
    ticket_id: Optional[int] = None
    room_name: Optional[str] = None

class VoiceTranscriptRequest(BaseModel):
    ticket_id: int
    transcript: str
    duration_seconds: Optional[int] = None

@router.post("/voice/token")
async def get_voice_room_token(
    payload: VoiceTokenRequest,
    current_user: User = Depends(get_current_user)
):
    """
    Generate a LiveKit JWT access token when LiveKit Cloud credentials are configured.
    """
    livekit_url = os.getenv("LIVEKIT_URL", "").strip()
    livekit_api_key = os.getenv("LIVEKIT_API_KEY", "").strip()
    livekit_api_secret = os.getenv("LIVEKIT_API_SECRET", "").strip()

    if not livekit_url or not livekit_api_key or not livekit_api_secret:
        raise HTTPException(status_code=503, detail="LiveKit voice room credentials are not configured.")

    room_name = payload.room_name or (f"support-ticket-{payload.ticket_id}" if payload.ticket_id else f"support-user-{current_user.id}")
    participant_identity = f"user-{current_user.id}"
    participant_name = current_user.name or f"User #{current_user.id}"

    token = (
        AccessToken(livekit_api_key, livekit_api_secret)
        .with_identity(participant_identity)
        .with_name(participant_name)
        .with_grants(VideoGrants(
            room_join=True,
            room=room_name,
            can_publish=True,
            can_subscribe=True,
        ))
        .to_jwt()
    )

    return {
        "server_url": livekit_url,
        "token": token,
        "room_name": room_name,
        "identity": participant_identity,
        "participant_name": participant_name
    }

@router.post("/voice/transcript")
async def save_voice_transcript(
    payload: VoiceTranscriptRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Save the completed voice call transcript once to the authenticated owner's support ticket.
    """
    clean_transcript = (payload.transcript or "").strip()
    if not clean_transcript:
        return {"status": "skipped", "message": "Empty transcript"}

    ticket = db.query(Ticket).filter(Ticket.id == payload.ticket_id).first()
    if not ticket:
        raise HTTPException(status_code=404, detail="Ticket not found")

    if ticket.user_id != current_user.id and not getattr(current_user, "is_admin", False) and current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Not authorized to update this ticket")

    duration_line = ""
    if payload.duration_seconds is not None and payload.duration_seconds > 0:
        mins, secs = divmod(int(payload.duration_seconds), 60)
        duration_line = f"Duration: {mins:02d}:{secs:02d}\n"

    formatted_message = f"🎙️ [Voice Support Call Transcript]\n{duration_line}\n{clean_transcript}"

    new_msg = TicketMessage(
        ticket_id=payload.ticket_id,
        sender_id=current_user.id,
        sender_role="system",
        message=formatted_message,
        is_read=True,
        created_at=datetime.now(timezone.utc)
    )
    db.add(new_msg)
    ticket.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(new_msg)

    msg_payload = {
        "id": new_msg.id,
        "ticket_id": new_msg.ticket_id,
        "sender_id": new_msg.sender_id,
        "sender_role": "system",
        "sender_name": "Lavoo Voice Assistant",
        "message": new_msg.message,
        "content": new_msg.message,
        "is_read": new_msg.is_read,
        "created_at": new_msg.created_at.isoformat()
    }
    await manager.broadcast(json.dumps({
        "type": "new_message",
        "payload": msg_payload
    }))
    await notification_manager.send_personal_message(json.dumps({
        "type": "new_message",
        "payload": msg_payload
    }), ticket.user_id)

    return {"status": "success", "message_id": new_msg.id, "ticket_id": ticket.id}


class VoiceChatRequest(BaseModel):
    ticket_id: Optional[int] = None
    user_speech: str
    conversation_history: Optional[List[Dict[str, str]]] = []


def _clean_voice_reply_text(raw_text: str) -> str:
    """Strip reasoning tags, markdown artifacts, and em/en dashes for natural TTS output."""
    text = re.sub(r"<think>.*?</think>", "", raw_text or "", flags=re.DOTALL).strip()
    text = text.replace("\u2014", ", ").replace("\u2013", ", ")
    text = re.sub(r"[*#`_]", "", text)
    return " ".join(text.split()).strip()


def _generate_voice_reply(messages: List[Dict[str, str]], is_sensitive: bool) -> str:
    """Generate a concise spoken-ready response using NVIDIA NIM first, then Grok fallback."""
    nvidia_api_key = os.getenv("NVIDIA_API_KEY", "").strip()
    grok_api_key = os.getenv("XAI_API_KEY", "").strip()

    from openai import OpenAI

    ai_reply_text = ""
    if nvidia_api_key:
        try:
            client = OpenAI(
                base_url="https://integrate.api.nvidia.com/v1",
                api_key=nvidia_api_key,
                timeout=14.0,
            )
            model_name = (
                os.getenv("CUSTOMER_SERVICE_VOICE_NVIDIA_MODEL")
                or os.getenv("CUSTOMER_SERVICE_NVIDIA_MODEL")
                or os.getenv("VOO_NVIDIA_MODEL")
                or "nvidia/nemotron-3-ultra-550b-a55b"
            ).strip()
            completion = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.6,
                max_tokens=900,
            )
            if completion and completion.choices:
                ai_reply_text = _clean_voice_reply_text(completion.choices[0].message.content or "")
        except Exception as exc:
            print(f"NVIDIA voice call error: {exc}")

    if not ai_reply_text and grok_api_key:
        try:
            client = OpenAI(
                base_url="https://api.x.ai/v1",
                api_key=grok_api_key,
                timeout=14.0,
            )
            model_name = os.getenv("CUSTOMER_SERVICE_GROK_MODEL", "grok-4-1-fast-reasoning").strip()
            completion = client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.6,
                max_tokens=900,
            )
            if completion and completion.choices:
                ai_reply_text = _clean_voice_reply_text(completion.choices[0].message.content or "")
        except Exception as exc:
            print(f"Grok voice fallback error: {exc}")

    if ai_reply_text:
        return ai_reply_text

    if is_sensitive:
        return (
            "I have flagged this billing or account issue in your support ticket right now. "
            "A human administrator will review it and follow up within 24 hours."
        )
    return (
        "I heard your question and logged our conversation. "
        "Please check your Decision Engine dashboard or let me know a quick follow-up detail so I can help further."
    )


@router.post("/voice/chat")
async def process_voice_chat(
    payload: VoiceChatRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """
    Process a spoken or typed voice-support turn via NVIDIA NIM (with Grok fallback),
    enforce ticket ownership, and flag or auto-create a ticket on sensitive escalations.
    Transcript persistence happens cleanly once at call end via POST /voice/transcript.
    """
    user_text = (payload.user_speech or "").strip()
    if not user_text:
        raise HTTPException(status_code=400, detail="User speech cannot be empty")

    ticket: Optional[Ticket] = None
    if payload.ticket_id is not None:
        ticket = db.query(Ticket).filter(Ticket.id == payload.ticket_id).first()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if ticket.user_id != current_user.id and not getattr(current_user, "is_admin", False) and current_user.role != "admin":
            raise HTTPException(status_code=403, detail="Not authorized for this ticket")

    category_val = ticket.category if ticket and ticket.category else "general"
    is_sensitive, _reason = _classify_support_sensitivity(category_val, user_text)

    escalated = False
    if is_sensitive:
        escalated = True
        if ticket is None:
            lowered = user_text.lower()
            inferred_cat = (
                "billing"
                if any(w in lowered for w in ("refund", "charge", "payout", "commission", "billing", "payment", "stripe", "flutterwave"))
                else "account"
                if any(w in lowered for w in ("hack", "email", "login", "2fa", "password", "account"))
                else "general"
            )
            ticket = Ticket(
                user_id=current_user.id,
                category=inferred_cat,
                issue=user_text[:200],
                status="open",
                created_at=datetime.now(timezone.utc),
                updated_at=datetime.now(timezone.utc),
            )
            db.add(ticket)
            db.commit()
            db.refresh(ticket)
        else:
            ticket.status = "open"
            ticket.updated_at = datetime.now(timezone.utc)
            db.commit()

    caller_name = (current_user.name or "").strip().split(" ")[0] or "there"
    voice_prompt = (
        f"You are the official Lavoo Voice Support Assistant speaking live with {caller_name}.\n\n"
        f"{LAVOO_KNOWLEDGE_BASE}\n\n"
        "SPOKEN VOICE CONVERSATION RULES:\n"
        "1. Speak naturally, warmly, and concisely in 1 to 3 spoken sentences.\n"
        "2. STRICTLY NO markdown symbols, asterisks, hashtags, bullet points, em dashes, or raw URLs.\n"
        "3. Use the exact plan names, 3-day full Premium trial, Decision Engine missions, Build Room topics, and Builder Bonus rules above. Never invent outdated dollar prices.\n"
        "4. Escalations: If the caller requests a refund, billing dispute, payout error, or account security help, reassure them warmly that their ticket is open and flagged for a human administrator within 24 hours.\n"
    )

    messages: List[Dict[str, str]] = [{"role": "system", "content": voice_prompt}]
    if payload.conversation_history:
        for turn in payload.conversation_history[-8:]:
            role = turn.get("role", "user")
            content = (turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content[:800]})

    messages.append({"role": "user", "content": user_text[:1000]})

    ai_reply_text = await asyncio.to_thread(_generate_voice_reply, messages, is_sensitive)

    return {
        "reply": ai_reply_text,
        "ticket_id": ticket.id if ticket else None,
        "escalated": escalated,
    }
