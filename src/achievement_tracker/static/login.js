(() => {
  const prefersReducedMotion =
    window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const canvas = document.getElementById("trophy-canvas");
  const authCard = document.getElementById("auth-card");
  const crestWrap = document.getElementById("crest-wrap");
  const authTabsWrap = document.querySelector(".auth-tabs");
  const tabSignin = document.getElementById("tab-signin");
  const tabSignup = document.getElementById("tab-signup");
  const formSignin = document.getElementById("form-signin");
  const formSignup = document.getElementById("form-signup");
  const viewport = document.getElementById("panels-viewport");
  const unlockBanner = document.getElementById("unlock-banner");
  const unlockWelcomeName = document.getElementById("unlock-welcome-name");

  // 1. Obsidian & Gold interactive particle constellation canvas
  function initCanvas() {
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    let width = 0;
    let height = 0;
    const pointer = { x: -9999, y: -9999 };
    const particles = [];
    const COUNT = 54;

    const resize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      width = window.innerWidth;
      height = window.innerHeight;
      canvas.width = Math.floor(width * dpr);
      canvas.height = Math.floor(height * dpr);
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    };

    resize();
    window.addEventListener("resize", resize);
    window.addEventListener("mousemove", (e) => {
      pointer.x = e.clientX;
      pointer.y = e.clientY;
    });

    for (let i = 0; i < COUNT; i += 1) {
      particles.push({
        x: Math.random() * width,
        y: Math.random() * height,
        vx: (Math.random() - 0.5) * 0.35,
        vy: -0.15 - Math.random() * 0.35,
        r: 1.2 + Math.random() * 2.1,
        alpha: 0.22 + Math.random() * 0.55,
      });
    }

    const drawFrame = () => {
      ctx.clearRect(0, 0, width, height);

      for (let i = 0; i < particles.length; i += 1) {
        const p = particles[i];
        p.x += p.vx;
        p.y += p.vy;

        if (p.y < -12) {
          p.y = height + 12;
          p.x = Math.random() * width;
        }
        if (p.x < -12) p.x = width + 12;
        if (p.x > width + 12) p.x = -12;

        // Subtle pointer repulsion/parallax
        const dxMouse = p.x - pointer.x;
        const dyMouse = p.y - pointer.y;
        const distMouse = Math.hypot(dxMouse, dyMouse);
        if (distMouse > 0 && distMouse < 120) {
          const force = (1 - distMouse / 120) * 0.45;
          p.x += (dxMouse / distMouse) * force;
          p.y += (dyMouse / distMouse) * force;
        }

        ctx.beginPath();
        ctx.arc(p.x, p.y, p.r, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(245, 185, 66, ${p.alpha.toFixed(2)})`;
        ctx.fill();

        for (let j = i + 1; j < particles.length; j += 1) {
          const q = particles[j];
          const dist = Math.hypot(p.x - q.x, p.y - q.y);
          if (dist < 115) {
            const lineAlpha = (1 - dist / 115) * 0.14;
            ctx.beginPath();
            ctx.moveTo(p.x, p.y);
            ctx.lineTo(q.x, q.y);
            ctx.strokeStyle = `rgba(245, 185, 66, ${lineAlpha.toFixed(3)})`;
            ctx.lineWidth = 1;
            ctx.stroke();
          }
        }
      }

      if (!prefersReducedMotion) {
        window.requestAnimationFrame(drawFrame);
      }
    };

    drawFrame();
  }

  // 2. Unlock Gold Fanfare WebAudio chime on successful login/signup
  function playVaultUnlockFanfare() {
    if (prefersReducedMotion) return;
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx) return;
    try {
      const ctx = new AudioCtx();
      const now = ctx.currentTime;
      const playTone = (freq, offset, dur) => {
        const osc = ctx.createOscillator();
        const gain = ctx.createGain();
        osc.type = "triangle";
        osc.frequency.setValueAtTime(freq, now + offset);
        gain.gain.setValueAtTime(0.0001, now + offset);
        gain.gain.exponentialRampToValueAtTime(0.1, now + offset + 0.015);
        gain.gain.exponentialRampToValueAtTime(0.0001, now + offset + dur);
        osc.connect(gain);
        gain.connect(ctx.destination);
        osc.start(now + offset);
        osc.stop(now + offset + dur + 0.02);
      };
      playTone(523.25, 0.0, 0.14);
      playTone(659.25, 0.08, 0.16);
      playTone(783.99, 0.16, 0.2);
      playTone(1046.5, 0.25, 0.42);
    } catch (_) {}
  }

  // 3. Morphing tab switching + animated viewport height
  function syncViewportHeight(activeForm) {
    if (!viewport || !activeForm) return;
    viewport.style.height = `${activeForm.offsetHeight}px`;
  }

  function setMode(mode) {
    const isSignup = mode === "signup";
    authTabsWrap.setAttribute("data-active-mode", isSignup ? "signup" : "signin");
    tabSignin.classList.toggle("active", !isSignup);
    tabSignup.classList.toggle("active", isSignup);
    tabSignin.setAttribute("aria-selected", !isSignup ? "true" : "false");
    tabSignup.setAttribute("aria-selected", isSignup ? "true" : "false");

    formSignin.classList.toggle("active", !isSignup);
    formSignup.classList.toggle("active", isSignup);
    document.getElementById("signin-error").classList.add("hidden");
    document.getElementById("signup-error").classList.add("hidden");

    const targetForm = isSignup ? formSignup : formSignin;
    window.requestAnimationFrame(() => syncViewportHeight(targetForm));
  }

  tabSignin.addEventListener("click", () => setMode("signin"));
  tabSignup.addEventListener("click", () => setMode("signup"));
  window.addEventListener("resize", () => {
    const active = formSignup.classList.contains("active") ? formSignup : formSignin;
    syncViewportHeight(active);
  });

  // 4. Password eye toggles
  function wirePasswordToggle(btnId, inputId) {
    const btn = document.getElementById(btnId);
    const input = document.getElementById(inputId);
    if (!btn || !input) return;
    btn.addEventListener("click", () => {
      const reveal = input.type === "password";
      input.type = reveal ? "text" : "password";
      btn.textContent = reveal ? "Hide" : "Show";
      btn.setAttribute("aria-pressed", reveal ? "true" : "false");
    });
  }

  wirePasswordToggle("toggle-signin-pw", "signin-password");
  wirePasswordToggle("toggle-signup-pw", "signup-password");

  // 5. Real-time password strength meter
  const signupPwInput = document.getElementById("signup-password");
  const strengthLabel = document.getElementById("strength-label");
  const strengthBars = Array.from(document.querySelectorAll(".s-bar"));

  function updateStrengthMeter() {
    const val = signupPwInput.value || "";
    let score = 0;
    if (val.length >= 8) score += 1;
    if (/[A-Z]/.test(val) && /[a-z]/.test(val)) score += 1;
    if (/\d/.test(val)) score += 1;
    if (/[^A-Za-z0-9]/.test(val) || val.length >= 14) score += 1;
    if (val.length > 0 && val.length < 8) score = Math.min(score, 1);

    const labels = ["Enter 8+ characters", "Weak", "Fair", "Strong", "Legendary"];
    strengthBars.forEach((bar, idx) => {
      bar.className = "s-bar";
      if (idx < score && score > 0) {
        bar.classList.add(`lit-${score}`);
      }
    });
    strengthLabel.textContent = val.length === 0 ? labels[0] : labels[score] || "Weak";
  }

  signupPwInput.addEventListener("input", updateStrengthMeter);

  // 6. Error shake & submit helpers
  function showFormError(errEl, message) {
    errEl.textContent = message;
    errEl.classList.remove("hidden");
    authCard.classList.remove("shake");
    void authCard.offsetWidth;
    authCard.classList.add("shake");
    const active = formSignup.classList.contains("active") ? formSignup : formSignin;
    syncViewportHeight(active);
  }

  function setSubmitting(btn, isLoading, busyText, idleText) {
    btn.disabled = isLoading;
    const lbl = btn.querySelector(".btn-label");
    const spin = btn.querySelector(".btn-spinner");
    if (lbl) lbl.textContent = isLoading ? busyText : idleText;
    if (spin) spin.classList.toggle("hidden", !isLoading);
  }

  function triggerUnlockTransition(user, mode) {
    crestWrap.classList.add("unlocked");
    authCard.classList.add("entering-vault");
    const displayName = user?.display_name || "Champ";
    unlockWelcomeName.textContent =
      mode === "signup"
        ? `Welcome aboard, ${displayName}!`
        : `Welcome back, champ — ${displayName}!`;
    unlockBanner.classList.remove("hidden");
    playVaultUnlockFanfare();
    setTimeout(() => {
      window.location.assign("/");
    }, 680);
  }

  formSignin.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("signin-error");
    errEl.classList.add("hidden");

    const email = document.getElementById("signin-email").value.trim();
    const password = document.getElementById("signin-password").value;
    const rememberMe = document.getElementById("signin-remember").checked;
    if (!email || !password) {
      showFormError(errEl, "Enter both your Email ID and password.");
      return;
    }

    const submitBtn = document.getElementById("btn-signin-submit");
    setSubmitting(submitBtn, true, "Unlocking...", "Unlock Vault");
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email, password, remember_me: rememberMe }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showFormError(errEl, data.detail || "Sign in failed.");
        return;
      }
      triggerUnlockTransition(data.user, "signin");
    } catch (_) {
      showFormError(errEl, "Unable to reach local vault server.");
    } finally {
      setSubmitting(submitBtn, false, "Unlocking...", "Unlock Vault");
    }
  });

  formSignup.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = document.getElementById("signup-error");
    errEl.classList.add("hidden");

    const displayName = document.getElementById("signup-name").value.trim();
    const email = document.getElementById("signup-email").value.trim();
    const password = document.getElementById("signup-password").value;
    const confirmPw = document.getElementById("signup-confirm").value;
    const rememberMe = document.getElementById("signup-remember").checked;

    if (displayName.length < 2) {
      showFormError(errEl, "Display name must be at least 2 characters.");
      return;
    }
    if (!email) {
      showFormError(errEl, "Enter a valid Email ID.");
      return;
    }
    if (password.length < 8) {
      showFormError(errEl, "Password must be at least 8 characters long.");
      return;
    }
    if (password !== confirmPw) {
      showFormError(errEl, "Passwords do not match.");
      return;
    }

    const submitBtn = document.getElementById("btn-signup-submit");
    setSubmitting(submitBtn, true, "Creating Vault Account...", "Create Account & Enter");
    try {
      const res = await fetch("/api/auth/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          display_name: displayName,
          email,
          password,
          remember_me: rememberMe,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        showFormError(errEl, data.detail || "Could not create account.");
        return;
      }
      triggerUnlockTransition(data.user, "signup");
    } catch (_) {
      showFormError(errEl, "Unable to reach local vault server.");
    } finally {
      setSubmitting(submitBtn, false, "Creating Vault Account...", "Create Account & Enter");
    }
  });

  // Initial setup
  initCanvas();
  const initialMode =
    new URLSearchParams(window.location.search).get("mode") ||
    document.body.dataset.initialMode ||
    "signin";
  setMode(initialMode === "signup" ? "signup" : "signin");
})();
