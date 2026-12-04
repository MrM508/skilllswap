document.addEventListener("DOMContentLoaded", () => {
    const box = document.getElementById("chat-messages");
    const form = document.getElementById("chat-form");
    const input = document.getElementById("message-input");
    const button = document.getElementById("send-btn");

    const skillId = box.dataset.skillId;
    const currentUserId = Number(box.dataset.currentUserId);
    const chatType = box.dataset.chatType;
    const peerId = Number(box.dataset.peerId) || 0;

    let lastId = 0;
    box.querySelectorAll("[data-msg-id]").forEach(el => {
        lastId = Math.max(lastId, Number(el.dataset.msgId));
    });
    box.scrollTop = box.scrollHeight;

    function appendMessage(msg) {
        const empty = box.querySelector(".cr-empty-chat");
        if (empty) empty.remove();

        const isMine = Number(msg.sender_id) === currentUserId;
        
        const wrap = document.createElement("div");
        wrap.className = "cr-msg-wrap " + (isMine ? "mine" : "other");
        wrap.dataset.msgId = msg.id;

        let senderHtml = "";
        if (chatType === "group" && !isMine) {
            senderHtml = `<div class="cr-msg-sender">${escapeHtml(msg.sender_name || 'Student')}</div>`;
        }

        const time = msg.created_at ? msg.created_at.substring(11, 16) : new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

        wrap.innerHTML = `
            ${senderHtml}
            <div class="cr-msg-bubble">
                ${escapeHtml(msg.content)}
                <span class="cr-msg-time">${escapeHtml(time)}</span>
            </div>
        `;

        box.appendChild(wrap);
        lastId = Math.max(lastId, Number(msg.id || 0));
        box.scrollTop = box.scrollHeight;
    }

    form.addEventListener("submit", async (e) => {
        e.preventDefault();
        const content = input.value.trim();
        if (!content) return;

        button.disabled = true;
        try {
            const res = await fetch(`/skills/${skillId}/classroom/send`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    content: content,
                    chat_type: chatType,
                    receiver_id: chatType === "private" ? peerId : null
                })
            });
            const data = await res.json();
            if (!res.ok || !data.ok) throw new Error(data.error || "Failed to send");
            
            input.value = "";
            appendMessage(data.message);
        } catch (err) {
            alert(err.message);
        } finally {
            button.disabled = false;
            input.focus();
        }
    });

    // poll only while the tab is visible
    setInterval(async () => {
        if (document.hidden) return;
        try {
            const params = new URLSearchParams({ type: chatType, after: String(lastId) });
            if (chatType === "private") params.set("peer_id", String(peerId));
            const res = await fetch(`/skills/${skillId}/classroom/messages?${params}`);
            const data = await res.json();
            if (res.ok && data.ok) data.messages.forEach(appendMessage);
        } catch (e) {}
    }, 4000);
});
