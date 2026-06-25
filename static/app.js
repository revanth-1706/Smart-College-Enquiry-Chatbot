const el = (sel) => document.querySelector(sel);
const chat = el('#chat');
const pill = el('#sessionPill');
const pillDot = el('#pillDot');
const pillText = el('#pillText');
const toast = el('#toast');
const modeLoginBtn = el('#modeLoginBtn');
const modeRegisterBtn = el('#modeRegisterBtn');
const loginBtn = el('#loginBtn');
const registerBtn = el('#registerBtn');
const sendBtn = el('#sendBtn');
const messageInput = el('#message');
const roleSelect = el('#role');
const chatStatus = el('#chatStatus');

const API_BASE = window.location.origin;

async function apiFetch(path, opts = {}){
  return fetch(API_BASE + path, {
    credentials: 'include',
    cache: 'no-store',
    ...opts,
    headers: {
      'Content-Type': 'application/json',
      ...(opts.headers || {}),
    }
  });
}

function addMsg(kind, text, sources = []){
  const row = document.createElement('div');
  row.className = `msg ${kind}`;
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  if (kind === 'bot'){
    const t = document.createElement('div');
    t.className = 'botText';
    t.textContent = text;
    bubble.appendChild(t);
  } else {
    bubble.textContent = text;
  }
  row.appendChild(bubble);

  // Sources intentionally hidden in UI (user requested text-only answers).

  chat.appendChild(row);
  chat.scrollTop = chat.scrollHeight;
}

function addTypingIndicator(){
  const row = document.createElement('div');
  row.className = 'msg bot typing';
  row.id = 'typingIndicator';

  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.innerHTML = '<span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>';
  row.appendChild(bubble);

  chat.appendChild(row);
  chat.scrollTop = chat.scrollHeight;
}

function removeTypingIndicator(){
  const node = el('#typingIndicator');
  if (node) node.remove();
}

function setPendingUI(pending){
  isPending = pending;
  messageInput.disabled = pending;
  sendBtn.disabled = pending;
  sendBtn.classList.toggle('loading', pending);
  chatStatus.textContent = pending ? 'Assistant is typing...' : 'Ready';
}

function clearChat(){
  chat.innerHTML = '';
}

let authMode = 'login';
let isPending = false;
let sessionState = { authenticated: false };

function setAuthMode(mode){
  authMode = mode;
  const isLogin = mode === 'login';
  modeLoginBtn.classList.toggle('active', isLogin);
  modeRegisterBtn.classList.toggle('active', !isLogin);
  loginBtn.style.display = isLogin ? 'inline-block' : 'none';
  registerBtn.style.display = isLogin ? 'none' : 'inline-block';
  toast.textContent = '';
}

async function refreshSession(){
  const r = await apiFetch('/api/me', { method: 'GET', headers: {} });
  const data = await r.json();
  sessionState = data || { authenticated: false };
  if (data.authenticated){
    pillDot.classList.add('ok');
    pillText.textContent = `${data.role} - ${data.username}`;
  } else {
    pillDot.classList.remove('ok');
    pillText.textContent = 'Not logged in';
  }
  return data;
}

async function login(){
  toast.textContent = '';
  const username = el('#username').value.trim();
  const password = el('#password').value;
  const role = roleSelect.value;
  const r = await apiFetch('/api/login', {
    method: 'POST',
    body: JSON.stringify({username, password, role})
  });
  const data = await r.json();
  if (!r.ok){
    toast.textContent = data.error || 'Login failed';
    return;
  }
  await refreshSession();
  clearChat();
  addMsg('bot', `Welcome, ${data.username} (${data.role})! Ask your question.`);
}

async function register(){
  toast.textContent = '';
  const username = el('#username').value.trim();
  const password = el('#password').value;
  const role = roleSelect.value;
  const r = await apiFetch('/api/register', {
    method: 'POST',
    body: JSON.stringify({username, password, role})
  });
  const data = await r.json();
  if (!r.ok){
    toast.textContent = data.error || 'Account creation failed';
    return;
  }
  await refreshSession();
  clearChat();
  addMsg('bot', `Account created. Hi ${data.username} (${data.role}). What can I help you with?`);
  setAuthMode('login');
}

async function logout(){
  toast.textContent = '';
  await apiFetch('/api/logout', { method:'POST' });
  await refreshSession();
  clearChat();
  addMsg('bot', 'You are logged out. Please login to continue.');
}

async function send(){
  toast.textContent = '';
  if (isPending) return;
  if (!sessionState.authenticated){
    addMsg('bot', 'Please create an account or login first.');
    return;
  }
  const message = messageInput.value.trim();
  if (!message) return;
  messageInput.value = '';
  addMsg('user', message);

  setPendingUI(true);
  addTypingIndicator();

  try {
    const r = await apiFetch('/api/chat', {
      method: 'POST',
      body: JSON.stringify({message})
    });

    let data = null;
    try {
      data = await r.json();
    } catch (e) {
      data = null;
    }

    if (!r.ok){
      removeTypingIndicator();
      addMsg('bot', (data && data.error) ? data.error : 'Please login first, then try again.');
      return;
    }
    removeTypingIndicator();
    addMsg('bot', data.reply || 'No reply generated.', data.sources || []);
  } catch (e) {
    removeTypingIndicator();
    addMsg('bot', 'Network error. Please try again.');
  } finally {
    setPendingUI(false);
    messageInput.focus();
  }
}

loginBtn.addEventListener('click', login);
registerBtn.addEventListener('click', register);
el('#logoutBtn').addEventListener('click', logout);
sendBtn.addEventListener('click', send);
el('#message').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') send();
});
modeLoginBtn.addEventListener('click', () => setAuthMode('login'));
modeRegisterBtn.addEventListener('click', () => setAuthMode('register'));

(async function init(){
  setAuthMode('login');
  // Always start in a clearly logged-out UI state to avoid confusion.
  // (Session cookies can persist across refreshes; user asked to not show a name before login.)
  try { await apiFetch('/api/logout', { method: 'POST' }); } catch (e) {}
  await refreshSession();
  clearChat();
  addMsg('bot', 'Hi! Please create an account or login to start.');
})();
