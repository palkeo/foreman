// -- State --
var currentConversationId = null;
var eventSource = null;

// -- API helper --
function api(method, path, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) {
        opts.headers["Content-Type"] = "application/json";
        opts.body = JSON.stringify(body);
    }
    return fetch(path, opts).then(function(resp) {
        if (!resp.ok) throw new Error(resp.status + " " + resp.statusText);
        return resp.json();
    });
}

// -- Session status --
function setSessionStatus(state) {
    // state: "none" | "active"
    var el = document.getElementById("session-status");
    if (state === "none") {
        el.innerHTML = '<span class="status-dot none"></span>No active session';
    } else if (state === "active") {
        el.innerHTML = '<span class="status-dot active"></span>Session active';
    } else {
        el.innerHTML = "";
    }
}

// -- Conversation list --
function loadConversations() {
    api("GET", "/api/conversations").then(function(conversations) {
        renderConversationList(conversations);
    });
}

function renderConversationList(conversations) {
    var list = document.getElementById("conversation-list");
    list.innerHTML = "";
    conversations.forEach(function(conv) {
        var item = document.createElement("div");
        item.className = "conversation-item" +
            (conv.id === currentConversationId ? " active" : "");
        item.onclick = function(e) {
            if (e.target.classList.contains("conv-delete")) return;
            selectConversation(conv);
        };

        if (conv.session_name) {
            var dot = document.createElement("span");
            dot.className = "conv-dot active";
            item.appendChild(dot);
        }

        var title = document.createElement("span");
        title.className = "conv-title";
        title.textContent = conv.title;
        item.appendChild(title);

        var del = document.createElement("button");
        del.className = "conv-delete";
        del.textContent = "\u00d7";
        del.title = "End session";
        del.onclick = function(e) {
            e.stopPropagation();
            endSession(conv.id);
        };
        item.appendChild(del);

        list.appendChild(item);
    });
}

function createConversation() {
    var title = prompt("Conversation title:", "New conversation");
    if (title === null) return;  // cancelled
    title = title.trim() || "New conversation";
    api("POST", "/api/conversations", { title: title }).then(function(conv) {
        selectConversation(conv);
        loadConversations();
    });
}

function selectConversation(conv) {
    currentConversationId = conv.id;

    document.getElementById("chat-header").textContent = conv.title || "Conversation";
    document.getElementById("empty-state").style.display = "none";
    document.getElementById("messages-container").classList.add("visible");

    // Update active state in sidebar
    var items = document.querySelectorAll(".conversation-item");
    items.forEach(function(item) { item.classList.remove("active"); });

    // Session status indicator
    setSessionStatus(conv.session_name ? "active" : "none");

    // Load messages
    api("GET", "/api/conversations/" + conv.id + "/messages").then(function(messages) {
        renderMessages(messages);
        scrollToBottom();
    });

    // Connect SSE
    connectSSE(conv.id);
    loadConversations();
}

function endSession(id) {
    api("DELETE", "/api/conversations/" + id).then(function() {
        loadConversations();
    });
}

// -- SSE --
function connectSSE(conversationId) {
    if (eventSource) {
        eventSource.close();
        eventSource = null;
    }
    eventSource = new EventSource("/api/conversations/" + conversationId + "/events");
    eventSource.onmessage = function(event) {
        var data = JSON.parse(event.data);
        if (data.type === "message" && conversationId === currentConversationId) {
            appendMessage(data.message);
            scrollToBottom();
        } else if (data.type === "session_started") {
            setSessionStatus("active");
            loadConversations();
        } else if (data.type === "session_ended") {
            setSessionStatus("none");
            loadConversations();
        }
    };
    eventSource.onerror = function() {
        // Browser will auto-reconnect
    };
}

// -- Messages --
function renderMessages(messages) {
    var container = document.getElementById("messages");
    container.innerHTML = "";
    messages.forEach(function(msg) {
        appendMessage(msg);
    });
}

function appendMessage(msg) {
    var container = document.getElementById("messages");

    var wrapper = document.createElement("div");
    wrapper.className = "message " + msg.role;

    var bubble = document.createElement("div");
    bubble.className = "message-bubble";
    bubble.innerHTML = formatContent(msg.content);
    wrapper.appendChild(bubble);

    var meta = document.createElement("div");
    meta.className = "message-meta";
    meta.textContent = formatTime(msg.created_at);
    wrapper.appendChild(meta);

    container.appendChild(wrapper);
}

function formatContent(text) {
    // Escape HTML
    var escaped = text.replace(/&/g, "&amp;")
                      .replace(/</g, "&lt;")
                      .replace(/>/g, "&gt;");

    // Code blocks: ```lang\n...\n```
    escaped = escaped.replace(/```(\w*)\n([\s\S]*?)```/g, function(match, lang, code) {
        return "<pre><code>" + code.trimEnd() + "</code></pre>";
    });

    // Inline code: `...`
    escaped = escaped.replace(/`([^`\n]+)`/g, "<code>$1</code>");

    // Bold: **...**
    escaped = escaped.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");

    // Italic: *...*
    escaped = escaped.replace(/\*([^*]+)\*/g, "<em>$1</em>");

    // Wrap remaining text in paragraphs (split on double newline)
    var parts = escaped.split(/\n\n/);
    var result = parts.map(function(part) {
        if (part.startsWith("<pre>")) return part;
        return "<p>" + part.replace(/\n/g, "<br>") + "</p>";
    }).join("");

    return result;
}

function formatTime(isoString) {
    if (!isoString) return "";
    try {
        var d = new Date(isoString);
        return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    } catch (e) {
        return "";
    }
}

function scrollToBottom() {
    var container = document.getElementById("messages");
    container.scrollTop = container.scrollHeight;
}

// -- Send message --
document.getElementById("message-form").addEventListener("submit", function(e) {
    e.preventDefault();
    sendMessage();
});

function sendMessage() {
    var input = document.getElementById("message-input");
    var content = input.value.trim();
    if (!content || !currentConversationId) return;
    input.value = "";
    autoResize();

    // Optimistic render
    var now = new Date().toISOString();
    appendMessage({ role: "user", content: content, created_at: now });
    scrollToBottom();

    api("POST", "/api/conversations/" + currentConversationId + "/messages", {
        content: content
    }).catch(function(err) {
        console.error("Failed to send message:", err);
    });
}

// -- Textarea: Enter to send, Shift+Enter for newline, auto-resize --
var textarea = document.getElementById("message-input");

textarea.addEventListener("keydown", function(e) {
    if (e.key === "Enter" && !e.shiftKey) {
        e.preventDefault();
        sendMessage();
    }
});

textarea.addEventListener("input", autoResize);

function autoResize() {
    textarea.style.height = "auto";
    textarea.style.height = Math.min(textarea.scrollHeight, 200) + "px";
}

// -- Init --
document.getElementById("new-conversation-btn").addEventListener("click", createConversation);
loadConversations();
