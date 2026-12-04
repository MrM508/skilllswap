/* Google Identity Services sign-in, shared by login and register pages. */
(function () {
    const button = document.getElementById("googleButton");
    const errorEl = document.getElementById("googleError");
    if (!button) return;

    function fail(msg) { errorEl.textContent = msg; }

    function handleCredential(response) {
        errorEl.textContent = "";
        fetch(button.dataset.loginUrl, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ credential: response.credential })
        })
            .then(async res => {
                const data = await res.json();
                if (!res.ok || !data.ok) throw new Error(data.error || "Google sign-in failed");
                window.location.href = data.redirect;
            })
            .catch(err => fail(err.message));
    }

    function init() {
        const clientId = button.dataset.clientId;
        if (!clientId) return fail("Google sign-in is not configured.");
        if (!window.google || !window.google.accounts) return fail("Could not load Google services.");
        google.accounts.id.initialize({ client_id: clientId, callback: handleCredential });
        google.accounts.id.renderButton(button, {
            theme: "outline", size: "large", text: "continue_with", shape: "rectangular", width: 300
        });
    }

    window.addEventListener("load", init);   // async GSI script delays `load`
})();
