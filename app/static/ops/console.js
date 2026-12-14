let countdownInterval;
let selectedSample;
function loadSample(riderId, text) {
    document.getElementById('simRiderId').value = riderId;
    const input = document.getElementById('simText');
    input.value = text;
    selectedSample = { riderId, text };
    input.focus();
}

async function sendSimulatedMessage() {
    const riderId = document.getElementById('simRiderId').value.trim() || 'R003';
    const text = document.getElementById('simText').value.trim();
    if (!text) {
        alert('Please enter a message.');
        return;
    }
    const btn = document.getElementById('simBtn');
    btn.disabled = true;
    btn.innerText = 'Sending...';
    const sampleTime = selectedSample?.riderId === riderId && selectedSample.text === text
        ? '2026-12-07T09:05:00+05:30'
        : undefined;

    try {
        const res = await fetch('/messages', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                message_id: 'web_sim_' + crypto.randomUUID(),
                rider_id: riderId,
                text: text,
                received_at: sampleTime
            })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || 'Message could not be processed');

        // Show rich chat bubble preview
        const chatContainer = document.getElementById('simChatContainer');
        const userText = document.getElementById('simUserText');
        const userTag = document.getElementById('simUserRiderTag');
        const replyText = document.getElementById('simReplyText');

        userTag.innerText = riderId;
        userText.innerText = text;
        replyText.innerText = data.reply || JSON.stringify(data);
        chatContainer.hidden = false;

        const status = document.getElementById('simStatusText');
        const traceUrl = `/ops?rider_id=${encodeURIComponent(riderId)}#rider-trace`;
        document.getElementById('simTraceLink').href = traceUrl;

        clearInterval(countdownInterval);
        let remainingSeconds = 30;
        status.textContent = `Reply received. Refreshing trace in ${remainingSeconds}s.`;
        countdownInterval = setInterval(() => {
            remainingSeconds--;
            if (remainingSeconds <= 0) {
                clearInterval(countdownInterval);
                window.location.href = traceUrl;
                return;
            }
            status.textContent = `Reply received. Refreshing trace in ${remainingSeconds}s.`;
        }, 1000);
    } catch (err) {
        alert('Error sending message: ' + err.message);
    } finally {
        btn.disabled = false;
        btn.innerText = 'Send';
    }
}

async function handleAction(itemId, action) {
    if (!confirm(`Are you sure you want to ${action} item ${itemId}?`)) return;
    try {
        const res = await fetch(`/ops/${encodeURIComponent(itemId)}/${action}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' }
        });
        if (res.ok) {
            window.location.reload();
        } else {
            const data = await res.json();
            alert(`Error: ${data.detail || 'Action failed'}`);
        }
    } catch (err) {
        alert(`Network error: ${err.message}`);
    }
}

document.getElementById('sim-form')?.addEventListener('submit', event => {
    event.preventDefault();
    sendSimulatedMessage();
});

document.getElementById('queue').addEventListener('click', event => {
    const button = event.target.closest('button[data-action]');
    if (button) handleAction(button.dataset.item, button.dataset.action);
});
