/**
 * Moments (Temporary Updates) Logic
 * 
 * Handles fetching, displaying, uploading, and interacting with Moments.
 */

window.SDH = window.SDH || {};

SDH.Moments = (function() {
    let momentsData = []; // Array of { user_id, username, moments: [] }
    let currentUserId = null;
    let currentMomentIndex = 0;
    let progressTimer = null;
    let currentAudio = null;
    const MOMENT_DURATION = 30000; // 30 seconds standard duration per story/moment
    let countdownTimer = null;
    let isEditingCaption = false;
    let momentTotalMs = MOMENT_DURATION;
    let momentElapsedMs = 0;
    let momentRunStartedAt = 0;
    let isMomentPaused = false;
    let activePauseReasons = new Set();
    let isSendingReply = false;
    let replyListenersBound = false;

    // Floating background upload state
    const MU_RING_CIRCUMFERENCE = 2 * Math.PI * 23;
    const MAX_MOMENT_MEDIA_BYTES = 15 * 1024 * 1024;
    const MAX_MOMENT_AUDIO_BYTES = 5 * 1024 * 1024;
    const CLOUD_POLL_INTERVAL_MS = 250;
    let activeUploadXhr = null;
    let activeUploadPayload = null;
    let activeUploadId = null;
    let progressPollTimer = null;
    let progressPollInFlight = false;
    let maxDisplayedPct = 0;
    let isUserCancelling = false;
    let floatAutoCloseTimer = null;

    // Keep track of viewed moments in localStorage
    let viewedMomentsKey = 'sdh_viewed_moments';
    let viewedMoments = {};
    const pendingViewRequests = new Set();

    // Privacy settings state
    let privacySettings = {
        privacy_type: 'all',
        custom_user_ids: [],
        friends: []
    };
    let uploadPrivacyType = null;
    let uploadCustomUserIds = null;
    let isFromUploadModal = false;

    // Self-contained SVG avatar generator to prevent broken image icons
    function getSvgAvatar(name) {
        const cleanName = (name || 'U').trim();
        let initial = (cleanName.charAt(0) || 'U').toUpperCase();
        if (cleanName.length === 2) {
            initial = cleanName.toUpperCase();
        }
        const colors = [
            ['#6366f1', '#4338ca'],
            ['#8b5cf6', '#6d28d9'],
            ['#ec4899', '#be185d'],
            ['#f59e0b', '#b45309'],
            ['#10b981', '#047857'],
            ['#06b6d4', '#0e7490'],
            ['#3b82f6', '#1d4ed8']
        ];
        const charCode = (initial.charCodeAt(0) || 0) + (initial.length > 1 ? initial.charCodeAt(1) : 0);
        const [col1, col2] = colors[charCode % colors.length];
        const fontSize = initial.length > 1 ? 34 : 44;
        const svg = `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100" width="100" height="100"><defs><linearGradient id="mg_${charCode}" x1="0%" y1="0%" x2="100%" y2="100%"><stop offset="0%" stop-color="${col1}"/><stop offset="100%" stop-color="${col2}"/></linearGradient></defs><circle cx="50" cy="50" r="50" fill="url(#mg_${charCode})"/><text x="50" y="55%" text-anchor="middle" dominant-baseline="middle" fill="#ffffff" font-family="-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif" font-size="${fontSize}" font-weight="700" letter-spacing="-1">${initial}</text></svg>`;
        return 'data:image/svg+xml;utf8,' + encodeURIComponent(svg);
    }
    let tempSelectedUserIds = new Set();
    let tempPrivacyType = 'all';

    function init() {
        viewedMomentsKey = `sdh_viewed_moments_${window.SDH_DATA.currentUserId}`;
        viewedMoments = JSON.parse(localStorage.getItem(viewedMomentsKey) || '{}');
        fetchMoments();
        loadPrivacySettings();
        _initMentionInputs();
        
        // Listen for websocket events from Chat
        document.addEventListener('sdh_ws_message', function(e) {
            const data = e.detail;
            if (data.type === 'new_moment') {
                handleNewMomentEvent(data.moment);
            } else if (data.type === 'delete_moment') {
                handleDeleteMomentEvent(data.user_id, data.moment_id);
            } else if (data.type === 'moment_viewed') {
                handleMomentViewedEvent(data.moment_id, data.viewer);
            } else if (data.type === 'moment_reacted') {
                handleMomentReactedEvent(data.moment_id, data.reaction);
            }
        });
    }

    function _initReplyListeners() {
        if (replyListenersBound) return;
        const mvReply = document.getElementById('mvReplyInput');
        if (!mvReply) return;
        replyListenersBound = true;

        const syncSendBtn = () => {
            const sendBtn = document.getElementById('mvReplySendBtn');
            if (sendBtn) sendBtn.classList.toggle('hidden', !mvReply.value.trim());
        };

        mvReply.addEventListener('focus', () => {
            pauseMoment('reply');
        });

        mvReply.addEventListener('input', () => {
            pauseMoment('reply');
            syncSendBtn();
        });

        mvReply.addEventListener('blur', () => {
            setTimeout(() => {
                if (isSendingReply || !currentUserId) return;
                if (document.activeElement === mvReply) return;
                const mentionMenu = document.getElementById('sdhMentionAutocomplete') || document.querySelector('.sdh-mention-menu:not(.hidden)');
                if (mentionMenu && mentionMenu.contains(document.activeElement)) return;
                if (!mvReply.value.trim()) {
                    resumeMoment('reply');
                }
            }, 160);
        });
    }

    function _initMentionInputs() {
        _initReplyListeners();
        if (!window.SDH?.Mentions) return;
        const muCaption = document.getElementById('muCaption');
        if (muCaption) window.SDH.Mentions.attach(muCaption, { getContext: () => ({ isMoments: true }) });
        const muText = document.getElementById('muTextContent');
        if (muText) window.SDH.Mentions.attach(muText, { getContext: () => ({ isMoments: true }) });
        const mvReply = document.getElementById('mvReplyInput');
        if (mvReply) {
            window.SDH.Mentions.attach(mvReply, {
                getContext: () => {
                    const userGroup = momentsData.find(g => g.user_id === currentUserId);
                    return { isMoments: true, author: userGroup ? userGroup.username : null };
                }
            });
        }
    }

    function _momentSeenKey(moment) {
        if (!moment || moment.id == null) return '';
        return moment.timestamp ? `${moment.id}:${moment.timestamp}` : String(moment.id);
    }

    function markViewed(momentOrId) {
        const key = typeof momentOrId === 'object' ? _momentSeenKey(momentOrId) : String(momentOrId || '');
        if (!key) return;
        viewedMoments[key] = true;
        localStorage.setItem(viewedMomentsKey, JSON.stringify(viewedMoments));
    }

    function isSeen(moment) {
        if (!moment || moment.id == null) return false;
        const tsKey = _momentSeenKey(moment);
        return Boolean(viewedMoments[tsKey]);
    }

    function isAllSeenForUser(userGroup) {
        return userGroup.moments.every(isSeen);
    }

    function _syncViewerCountAndListForMoment(moment) {
        if (!moment || !currentUserId) return;
        const myUserId = String(window.SDH_DATA?.currentUserId || '');
        if (String(currentUserId) !== myUserId) return;

        const userGroup = momentsData.find(g => String(g.user_id) === myUserId);
        const currentMoment = userGroup?.moments?.[currentMomentIndex];
        if (!currentMoment || String(currentMoment.id) !== String(moment.id)) return;

        const countEl = document.getElementById('mvViewsCount');
        if (countEl) {
            const totalViews = _buildMergedViewersList(currentMoment).length;
            countEl.innerText = totalViews;
        }
        const overlay = document.getElementById('mvViewsOverlay');
        if (overlay && !overlay.classList.contains('hidden')) {
            _renderViewsList(currentMoment);
        }
    }

    async function fetchMoments() {
        try {
            const res = await fetch('/messaging/api/moments/');
            if (!res.ok) return;
            const json = await res.json();
            if (json.status === 'ok') {
                // Merge server data with existing client data so neither
                // valid uploaded media URLs nor in-flight WS viewer/reaction updates are lost.
                const serverData = json.data;
                serverData.forEach(serverGroup => {
                    const clientGroup = momentsData.find(
                        g => String(g.user_id) === String(serverGroup.user_id)
                    );
                    serverGroup.moments.forEach(sm => {
                        const clientMoment = clientGroup?.moments?.find(
                            cm => String(cm.id) === String(sm.id)
                        );
                        if (!sm.media_url && !sm.storage_deleted && clientMoment?.media_url) {
                            sm.media_url = clientMoment.media_url;
                        }
                        if (clientMoment?.viewers?.length) {
                            const mergedViewers = [...(sm.viewers || [])];
                            clientMoment.viewers.forEach(cv => {
                                if (!mergedViewers.some(sv => String(sv.id) === String(cv.id))) {
                                    mergedViewers.push(cv);
                                }
                            });
                            sm.viewers = mergedViewers;
                        }
                        if (clientMoment?.reactions?.length) {
                            const mergedReactions = [...(sm.reactions || [])];
                            clientMoment.reactions.forEach(cr => {
                                if (!mergedReactions.some(sr => String(sr.user_id) === String(cr.user_id))) {
                                    mergedReactions.push(cr);
                                }
                            });
                            sm.reactions = mergedReactions;
                        }
                    });
                });
                momentsData = serverData;
                renderTray();

                if (currentUserId) {
                    const activeGroup = momentsData.find(g => String(g.user_id) === String(currentUserId));
                    const activeMoment = activeGroup?.moments?.[currentMomentIndex];
                    if (activeMoment) {
                        _syncViewerCountAndListForMoment(activeMoment);
                    }
                }
            }
        } catch (e) {
            console.error("Failed to fetch moments", e);
        }
    }

    function renderTray() {
        const trayContainer = document.getElementById('momentsTrayContainer');
        const tray = document.getElementById('momentsTray');
        const sidebarTray = document.getElementById('sidebarMomentsTray');
        if (!tray && !sidebarTray) return;

        const myId = String(window.SDH_DATA?.currentUserId || '');
        const myGroup = momentsData.find(g => String(g.user_id) === myId || g.username === window.SDH_DATA?.currentUser);
        const myAvatar = window.SDH_DATA?.currentUserAvatar || (myGroup && myGroup.avatar_url) || getSvgAvatar(window.SDH_DATA?.currentUser || 'You');

        // Build "Your Story" element
        let myStoryHtml = '';
        if (myGroup && myGroup.moments && myGroup.moments.length > 0) {
            const isSeen = isAllSeenForUser(myGroup);
            const ringClass = isSeen ? 'moment-ring-seen' : 'moment-ring';
            myStoryHtml = `
                <div class="flex flex-col items-center gap-1 cursor-pointer w-16 flex-shrink-0 group" onclick="SDH.Moments.openViewer(${myGroup.user_id})">
                    <div class="relative inline-flex items-center justify-center">
                        <div class="${ringClass} transition-transform group-hover:scale-105">
                            <img src="${myAvatar}" class="w-12 h-12 rounded-full border-2 border-divine-card object-cover block flex-shrink-0 bg-slate-100 dark:bg-divine-surface" onerror="this.onerror=null; this.src='${getSvgAvatar(window.SDH_DATA?.currentUser || 'You')}';" />
                        </div>
                        <button type="button" onclick="event.stopPropagation(); SDH.Moments.showUploadModal();" title="Add another story" class="absolute -bottom-0.5 -right-0.5 w-5 h-5 rounded-full bg-divine-gold text-black flex items-center justify-center font-bold text-xs shadow-md border-2 border-divine-card hover:scale-110 transition-transform">
                            +
                        </button>
                    </div>
                    <span class="text-[10px] text-slate-800 dark:text-white/90 font-medium w-full truncate text-center group-hover:text-divine-gold transition-colors">Your Story</span>
                </div>
            `;
        } else {
            myStoryHtml = `
                <div class="flex flex-col items-center gap-1 cursor-pointer w-16 flex-shrink-0 group" onclick="SDH.Moments.showUploadModal()">
                    <div class="relative inline-flex items-center justify-center">
                        <div class="moment-ring-empty border-2 border-dashed border-divine-gold/60 group-hover:border-divine-gold transition-colors">
                            <img src="${myAvatar}" class="w-12 h-12 rounded-full border-2 border-divine-card object-cover block flex-shrink-0 bg-slate-100 dark:bg-divine-surface opacity-85 group-hover:opacity-100 transition-opacity" onerror="this.onerror=null; this.src='${getSvgAvatar(window.SDH_DATA?.currentUser || 'You')}';" />
                        </div>
                        <div class="absolute -bottom-0.5 -right-0.5 w-5 h-5 rounded-full bg-divine-gold text-black flex items-center justify-center font-bold text-xs shadow-md border-2 border-divine-card group-hover:scale-110 transition-transform">
                            +
                        </div>
                    </div>
                    <span class="text-[10px] text-slate-600 dark:text-divine-muted group-hover:text-divine-gold font-medium w-full truncate text-center transition-colors">Add Story</span>
                </div>
            `;
        }

        // Friends' stories (excluding myGroup)
        const friendsGroups = momentsData.filter(g => String(g.user_id) !== myId && g.username !== window.SDH_DATA?.currentUser);
        friendsGroups.sort((a, b) => {
            const aSeen = isAllSeenForUser(a);
            const bSeen = isAllSeenForUser(b);
            if (aSeen === bSeen) return a.username.localeCompare(b.username);
            return aSeen ? 1 : -1;
        });

        let friendsHtml = '';
        friendsGroups.forEach(userGroup => {
            const ringClass = isAllSeenForUser(userGroup) ? 'moment-ring-seen' : 'moment-ring';
            const defaultAvatar = getSvgAvatar(userGroup.username);
            const avatarUrl = userGroup.avatar_url || (userGroup.moments[0] && userGroup.moments[0].moment_type === 'image' ? userGroup.moments[0].media_url : null) || defaultAvatar;

            friendsHtml += `
                <div class="flex flex-col items-center gap-1 cursor-pointer w-16 flex-shrink-0 group" onclick="SDH.Moments.openViewer(${userGroup.user_id})">
                    <div class="${ringClass} transition-transform group-hover:scale-105">
                        <img src="${avatarUrl}" class="w-12 h-12 rounded-full border-2 border-divine-card object-cover block flex-shrink-0 bg-slate-100 dark:bg-divine-surface" onerror="this.onerror=null; this.src='${defaultAvatar}';" />
                    </div>
                    <span class="text-[10px] text-slate-800 dark:text-white/80 w-full truncate text-center group-hover:text-divine-gold transition-colors">${userGroup.username}</span>
                </div>
            `;
        });

        const fullTrayHtml = myStoryHtml + friendsHtml;

        // Populate sidebar tray
        if (sidebarTray) {
            sidebarTray.innerHTML = fullTrayHtml;
        }

        // Populate header chat panel tray
        if (tray && trayContainer) {
            tray.innerHTML = fullTrayHtml;
            if (momentsData.length === 0) {
                trayContainer.classList.add('hidden');
            } else {
                trayContainer.classList.remove('hidden');
            }
        }
    }

    function handleNewMomentEvent(moment) {
        let userGroup = momentsData.find(g => g.user_id === moment.user_id);
        if (!userGroup) {
            userGroup = {
                user_id: moment.user_id,
                username: moment.username,
                avatar_url: moment.avatar_url || null,
                moments: []
            };
            momentsData.push(userGroup);
        } else if (moment.avatar_url && !userGroup.avatar_url) {
            userGroup.avatar_url = moment.avatar_url;
        }
        
        // Prevent duplicate moments from being added (e.g. from AJAX upload response + WS event)
        const existingIndex = userGroup.moments.findIndex(m => m.id == moment.id);
        if (existingIndex > -1) {
            userGroup.moments[existingIndex] = moment;
        } else {
            userGroup.moments.push(moment);
        }
        // Resort and render
        userGroup.moments.sort((a,b) => new Date(a.timestamp) - new Date(b.timestamp));
        renderTray();
    }

    function handleDeleteMomentEvent(userId, momentId) {
        const userGroup = momentsData.find(g => g.user_id === userId);
        if (userGroup) {
            userGroup.moments = userGroup.moments.filter(m => m.id !== momentId);
            if (userGroup.moments.length === 0) {
                momentsData = momentsData.filter(g => g.user_id !== userId);
            }
            renderTray();
            
            // If viewer is currently open and looking at this user
            if (currentUserId === userId) {
                if (userGroup.moments.length === 0) {
                    closeViewer();
                } else {
                    if (currentMomentIndex >= userGroup.moments.length) {
                        currentMomentIndex = userGroup.moments.length - 1;
                    }
                    playMoment();
                }
            }
        }
    }

    function handleMomentViewedEvent(momentId, viewer) {
        if (!viewer || viewer.id == null) return;
        const myUserId = String(window.SDH_DATA?.currentUserId || '');
        const userGroup = momentsData.find(g => String(g.user_id) === myUserId);
        if (!userGroup) return;

        const moment = userGroup.moments.find(m => String(m.id) === String(momentId));
        if (!moment) return;

        moment.viewers = moment.viewers || [];
        if (!moment.viewers.some(v => String(v.id) === String(viewer.id))) {
            moment.viewers.push(viewer);
            _syncViewerCountAndListForMoment(moment);
            renderTray();
        }
    }

    function handleMomentReactedEvent(momentId, reaction) {
        if (!reaction || reaction.user_id == null) return;
        const myUserId = String(window.SDH_DATA?.currentUserId || '');
        const userGroup = momentsData.find(g => String(g.user_id) === myUserId);
        if (userGroup) {
            const moment = userGroup.moments.find(m => String(m.id) === String(momentId));
            if (moment) {
                moment.reactions = moment.reactions || [];
                // Update or add reaction
                moment.reactions = moment.reactions.filter(r => String(r.user_id) !== String(reaction.user_id));
                moment.reactions.push(reaction);
                _syncViewerCountAndListForMoment(moment);
                
                // If we are currently watching this moment, show the reaction floating up!
                if (String(currentUserId) === myUserId) {
                    const currentMoment = userGroup.moments[currentMomentIndex];
                    if (currentMoment && String(currentMoment.id) === String(momentId)) {
                        // Float the emoji (Instagram Live style)
                        const floater = document.createElement('div');
                        floater.innerText = reaction.emoji;
                        // Randomize horizontal position slightly to make it look organic
                        const randomX = 40 + Math.random() * 20; // 40% to 60%
                        floater.className = 'fixed bottom-24 text-5xl animate-float-up pointer-events-none z-[100]';
                        floater.style.left = `${randomX}%`;
                        document.body.appendChild(floater);
                        setTimeout(() => floater.remove(), 1500);
                    }
                }
            }
        }
    }

    // ─── UPLOAD MODAL ─────────────────────────────────────────────────────────

    function _resetUploadFormFields() {
        const typeEl = document.getElementById('muType');
        const songEl = document.getElementById('muSongFile');
        const captionEl = document.getElementById('muCaption');
        const textEl = document.getElementById('muTextContent');
        if (typeEl) typeEl.value = 'image';
        if (songEl) songEl.value = '';
        if (captionEl) captionEl.value = '';
        if (textEl) textEl.value = '';
        clearMediaSelection();
        clearSoundtrackFile();
        clearSpotifySelection();
        setSoundtrackMode('upload');
        toggleUploadFields();
        uploadPrivacyType = privacySettings.privacy_type;
        uploadCustomUserIds = [...privacySettings.custom_user_ids];
        updateUploadPrivacyBadge();
    }

    function showUploadModal() {
        if (activeUploadXhr) {
            window.SDH?.Chat?.showToast?.('A moment is already uploading in the background.', 'info');
            const popup = document.getElementById('momentUploadFloatingPopup');
            if (popup && !popup.classList.contains('hidden')) {
                popup.classList.remove('mu-float-enter');
                void popup.offsetWidth;
                popup.classList.add('mu-float-enter');
            }
            return;
        }
        dismissFloatingUpload();
        _resetUploadFormFields();
        document.getElementById('momentUploadModal').classList.remove('hidden');
        _initMentionInputs();
    }

    function toggleUploadFields() {
        const type = document.getElementById('muType').value;
        const mediaGroup = document.getElementById('muMediaGroup');
        const textGroup = document.getElementById('muTextGroup');
        const fileInput = document.getElementById('muFile');
        const durationNotice = document.getElementById('muDurationNotice');

        if (type === 'text') {
            mediaGroup.classList.add('hidden');
            textGroup.classList.remove('hidden');
            clearMediaSelection();
        } else {
            mediaGroup.classList.remove('hidden');
            textGroup.classList.add('hidden');
            if (type === 'image') {
                fileInput.accept = 'image/*';
            }
            if (type === 'video') {
                fileInput.accept = 'video/*';
            }
        }
    }

    function handleMediaSelection(input) {
        const file = input && input.files && input.files[0];
        const previewBox = document.getElementById('muMediaPreviewBox');
        const img = document.getElementById('muPreviewImg');
        const vid = document.getElementById('muPreviewVid');
        const nameEl = document.getElementById('muPreviewFileName');
        const selectedLabelEl = document.getElementById('muSelectedFileLabel');
        const durationBadge = document.getElementById('muPreviewDurationBadge');
        const typeBadge = document.getElementById('muPreviewTypeBadge');
        const infoEl = document.getElementById('muPreviewInfo');

        if (!file) {
            clearMediaSelection();
            return;
        }

        if (selectedLabelEl) {
            selectedLabelEl.textContent = file.name;
            selectedLabelEl.title = file.name;
            selectedLabelEl.classList.remove('text-divine-muted');
            selectedLabelEl.classList.add('text-divine-text', 'font-medium');
        }
        if (nameEl) {
            nameEl.innerText = file.name;
            nameEl.title = file.name;
        }
        if (img) { img.classList.add('hidden'); img.src = ''; }
        if (vid) { vid.classList.add('hidden'); vid.src = ''; }

        if (file.type.startsWith('video/')) {
            document.getElementById('muType').value = 'video';
            if (typeBadge) typeBadge.innerText = 'Video';
            const videoUrl = URL.createObjectURL(file);
            if (vid) {
                vid.src = videoUrl;
                vid.classList.remove('hidden');
            }
            if (previewBox) previewBox.classList.remove('hidden');
        } else if (file.type.startsWith('image/')) {
            document.getElementById('muType').value = 'image';
            if (typeBadge) typeBadge.innerText = 'Photo';
            const imgUrl = URL.createObjectURL(file);
            if (img) {
                img.src = imgUrl;
                img.classList.remove('hidden');
            }
            if (previewBox) previewBox.classList.remove('hidden');
        } else {
            if (previewBox) previewBox.classList.add('hidden');
        }
    }

    function clearMediaSelection() {
        const fileInput = document.getElementById('muFile');
        if (fileInput) fileInput.value = '';
        const selectedLabelEl = document.getElementById('muSelectedFileLabel');
        if (selectedLabelEl) {
            selectedLabelEl.textContent = 'No file chosen';
            selectedLabelEl.title = 'No file chosen';
            selectedLabelEl.classList.add('text-divine-muted');
            selectedLabelEl.classList.remove('text-divine-text', 'font-medium');
        }
        const previewBox = document.getElementById('muMediaPreviewBox');
        if (previewBox) previewBox.classList.add('hidden');
        const img = document.getElementById('muPreviewImg');
        if (img) { img.src = ''; img.classList.add('hidden'); }
        const vid = document.getElementById('muPreviewVid');
        if (vid) { vid.src = ''; vid.classList.add('hidden'); }
    }

    // ─── SOUNDTRACK UI ────────────────────────────────────────────────────────
    
    function setSoundtrackMode(mode, fromUserClick = false) {
        const upGrp = document.getElementById('stUploadGroup');
        const spGrp = document.getElementById('stSpotifyGroup');
        const btnUp = document.getElementById('btnStUpload');
        const btnSp = document.getElementById('btnStSpotify');
        
        if (mode === 'upload') {
            // If already in upload mode, clicking it should open the file picker
            if (fromUserClick && !upGrp.classList.contains('hidden')) {
                const songInput = document.getElementById('muSongFile');
                if (songInput) songInput.click();
            }
            
            upGrp.classList.remove('hidden');
            spGrp.classList.add('hidden');
            btnUp.className = "flex-1 text-xs py-1.5 rounded-lg border border-divine-gold text-divine-gold bg-divine-gold/10 transition-all duration-200 active:scale-95 active:bg-divine-gold/20";
            btnSp.className = "flex-1 text-xs py-1.5 rounded-lg border border-divine-border text-divine-muted bg-transparent transition-all duration-200 active:scale-95 active:bg-divine-gold/10";
            clearSpotifySelection();
        } else {
            upGrp.classList.add('hidden');
            spGrp.classList.remove('hidden');
            btnSp.className = "flex-1 text-xs py-1.5 rounded-lg border border-divine-gold text-divine-gold bg-divine-gold/10 transition-all duration-200 active:scale-95 active:bg-divine-gold/20";
            btnUp.className = "flex-1 text-xs py-1.5 rounded-lg border border-divine-border text-divine-muted bg-transparent transition-all duration-200 active:scale-95 active:bg-divine-gold/10";
            document.getElementById('muSongFile').value = '';
            if (fromUserClick && window.SDH?.showComingSoon) {
                window.SDH.showComingSoon('Spotify integration');
            }
        }
    }

    function searchSpotify(query) {
        clearTimeout(searchTimeout);
        const resultsDiv = document.getElementById('spotifyResults');
        
        if (!query.trim()) {
            resultsDiv.classList.add('hidden');
            return;
        }

        searchTimeout = setTimeout(async () => {
            try {
                const res = await fetch(`/messaging/api/spotify/search/?q=${encodeURIComponent(query)}`);
                const data = await res.json();
                
                resultsDiv.innerHTML = '';
                if (data.tracks && data.tracks.length > 0) {
                    data.tracks.forEach(track => {
                        const div = document.createElement('div');
                        div.className = "flex items-center gap-2 p-2 hover:bg-white/10 cursor-pointer rounded-lg";
                        div.onclick = () => selectSpotifyTrack(track);
                        div.innerHTML = `
                            <img src="${track.album_art || ''}" class="w-8 h-8 rounded object-cover" />
                            <div class="flex-1 min-w-0">
                                <p class="text-xs text-white truncate">${track.title}</p>
                                <p class="text-[10px] text-white/50 truncate">${track.artist}</p>
                            </div>
                        `;
                        resultsDiv.appendChild(div);
                    });
                    resultsDiv.classList.remove('hidden');
                } else {
                    resultsDiv.classList.add('hidden');
                }
            } catch (e) {
                console.error(e);
            }
        }, 300);
    }

    function selectSpotifyTrack(track) {
        document.getElementById('spotifyResults').classList.add('hidden');
        document.getElementById('muSpotifySearch').value = '';
        document.getElementById('muSpotifySearch').classList.add('hidden');
        
        const selected = document.getElementById('spotifySelected');
        selected.classList.remove('hidden');
        document.getElementById('spotifyThumb').src = track.album_art || '';
        document.getElementById('spotifyTitle').innerText = track.title;
        document.getElementById('spotifyArtist').innerText = track.artist;
        
        document.getElementById('muSpotifyId').value = track.id;
        document.getElementById('muSpotifyInfo').value = JSON.stringify(track);
    }

    function clearSpotifySelection() {
        document.getElementById('spotifySelected').classList.add('hidden');
        document.getElementById('muSpotifySearch').classList.remove('hidden');
        document.getElementById('muSpotifySearch').value = '';
        document.getElementById('muSpotifyId').value = '';
        document.getElementById('muSpotifyInfo').value = '';
    }

    function updateSoundtrackFile(input) {
        const container = document.getElementById('stSelectedFileContainer');
        const nameSpan = document.getElementById('stSelectedFileName');
        if (input.files && input.files.length > 0) {
            nameSpan.innerText = input.files[0].name;
            container.classList.remove('hidden');
        } else {
            container.classList.add('hidden');
            nameSpan.innerText = '';
        }
    }

    function clearSoundtrackFile() {
        const input = document.getElementById('muSongFile');
        if (input) input.value = '';
        updateSoundtrackFile(input);
    }

    function _formatUploadBytes(bytes) {
        if (!bytes || bytes <= 0) return '0 B';
        if (bytes < 1024) return `${bytes} B`;
        if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
        return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
    }

    function _notifyUploadWarning(message) {
        if (window.SDH?.Chat?.showToast) {
            window.SDH.Chat.showToast(message, 'warning');
        } else {
            alert(message);
        }
    }

    function _revokeUploadPreviewUrl(payload) {
        if (payload && payload.previewUrl) {
            try {
                URL.revokeObjectURL(payload.previewUrl);
            } catch (_) {}
            payload.previewUrl = null;
        }
    }

    function _generateUploadId() {
        if (window.crypto?.randomUUID) {
            return 'mu_' + window.crypto.randomUUID().replace(/-/g, '').slice(0, 24);
        }
        return 'mu_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 12);
    }

    function _stopProgressPolling() {
        if (progressPollTimer) {
            clearInterval(progressPollTimer);
            progressPollTimer = null;
        }
        progressPollInFlight = false;
    }

    function _setFloatingRingProgress(percent, mode = 'uploading') {
        const pct = Math.max(0, Math.min(100, Math.round(percent || 0)));
        const ringEl = document.getElementById('muFloatRingProgress');
        const pctEl = document.getElementById('muFloatPercentText');
        const okEl = document.getElementById('muFloatSuccessIcon');
        const errEl = document.getElementById('muFloatErrorIcon');
        const cardEl = document.querySelector('#momentUploadFloatingPopup .mu-float-card');

        if (cardEl) {
            cardEl.classList.toggle('is-success', mode === 'success');
            cardEl.classList.toggle('is-error', mode === 'error');
        }

        if (ringEl) {
            ringEl.classList.toggle('animate-pulse', mode === 'finalizing');
            if (mode === 'success') {
                ringEl.setAttribute('stroke', '#10b981');
                ringEl.style.strokeDashoffset = '0';
            } else if (mode === 'error') {
                ringEl.setAttribute('stroke', '#ef4444');
                ringEl.style.strokeDashoffset = '0';
            } else {
                ringEl.setAttribute('stroke', 'url(#muRingGrad)');
                const offset = MU_RING_CIRCUMFERENCE * (1 - pct / 100);
                ringEl.style.strokeDashoffset = offset.toFixed(2);
            }
        }

        if (pctEl && okEl && errEl) {
            if (mode === 'success') {
                pctEl.classList.add('hidden');
                errEl.classList.add('hidden');
                okEl.classList.remove('hidden');
            } else if (mode === 'error') {
                pctEl.classList.add('hidden');
                okEl.classList.add('hidden');
                errEl.classList.remove('hidden');
            } else {
                okEl.classList.add('hidden');
                errEl.classList.add('hidden');
                pctEl.classList.remove('hidden');
                pctEl.textContent = `${pct}%`;
            }
        }
    }

    function _renderFloatingUploadPreview(payload) {
        const thumbBox = document.getElementById('muFloatThumbBox');
        const imgEl = document.getElementById('muFloatThumbImg');
        const vidEl = document.getElementById('muFloatThumbVid');
        const txtEl = document.getElementById('muFloatThumbTextIcon');
        if (!thumbBox || !imgEl || !vidEl || !txtEl) return;

        imgEl.classList.add('hidden');
        imgEl.removeAttribute('src');
        vidEl.classList.add('hidden');
        vidEl.removeAttribute('src');
        txtEl.classList.add('hidden');
        thumbBox.classList.remove('has-thumb');

        if (payload.type === 'text') {
            txtEl.classList.remove('hidden');
            thumbBox.classList.add('has-thumb');
        } else if (payload.previewUrl) {
            if (payload.isVideo) {
                vidEl.src = payload.previewUrl;
                vidEl.classList.remove('hidden');
            } else {
                imgEl.src = payload.previewUrl;
                imgEl.classList.remove('hidden');
            }
            thumbBox.classList.add('has-thumb');
        }
    }

    function _showFloatingUploadPopup(payload) {
        if (floatAutoCloseTimer) {
            clearTimeout(floatAutoCloseTimer);
            floatAutoCloseTimer = null;
        }

        const popup = document.getElementById('momentUploadFloatingPopup');
        if (!popup) return;

        const titleEl = document.getElementById('muFloatTitle');
        const subEl = document.getElementById('muFloatSubtitle');
        const sizeMetaEl = document.getElementById('muFloatSizeMeta');
        const cancelBtn = document.getElementById('muFloatCancelBtn');
        const closeBtn = document.getElementById('muFloatCloseBtn');
        const errorActions = document.getElementById('muFloatErrorActions');

        _renderFloatingUploadPreview(payload);
        _setFloatingRingProgress(0, 'uploading');

        if (titleEl) {
            if (payload.type === 'video') titleEl.textContent = 'Uploading video...';
            else if (payload.type === 'image') titleEl.textContent = 'Uploading photo...';
            else titleEl.textContent = 'Sharing moment...';
        }
        if (subEl) {
            subEl.classList.remove('whitespace-normal', 'break-words', 'line-clamp-2');
            subEl.classList.add('truncate');
            subEl.textContent = payload.labelName;
            subEl.title = payload.labelName;
        }
        if (sizeMetaEl) {
            if (payload.totalBytes > 0) {
                sizeMetaEl.textContent = `• 0 B / ${_formatUploadBytes(payload.totalBytes)}`;
                sizeMetaEl.classList.remove('hidden');
            } else {
                sizeMetaEl.textContent = '';
                sizeMetaEl.classList.add('hidden');
            }
        }

        cancelBtn?.classList.remove('hidden');
        closeBtn?.classList.add('hidden');
        errorActions?.classList.add('hidden');

        popup.classList.remove('hidden', 'mu-float-enter');
        void popup.offsetWidth;
        popup.classList.add('mu-float-enter');
    }

    function _showFloatingUploadError(errText) {
        _stopProgressPolling();
        const titleEl = document.getElementById('muFloatTitle');
        const subEl = document.getElementById('muFloatSubtitle');
        const sizeMetaEl = document.getElementById('muFloatSizeMeta');
        const cancelBtn = document.getElementById('muFloatCancelBtn');
        const closeBtn = document.getElementById('muFloatCloseBtn');
        const errorActions = document.getElementById('muFloatErrorActions');

        _setFloatingRingProgress(100, 'error');
        if (titleEl) titleEl.textContent = 'Upload failed';
        if (subEl) {
            subEl.classList.remove('truncate');
            subEl.classList.add('whitespace-normal', 'break-words', 'line-clamp-2');
            subEl.textContent = errText || 'Could not share moment.';
            subEl.title = subEl.textContent;
        }
        sizeMetaEl?.classList.add('hidden');
        cancelBtn?.classList.add('hidden');
        closeBtn?.classList.remove('hidden');
        errorActions?.classList.remove('hidden');
    }

    function dismissFloatingUpload() {
        if (activeUploadXhr) return;
        _stopProgressPolling();
        if (floatAutoCloseTimer) {
            clearTimeout(floatAutoCloseTimer);
            floatAutoCloseTimer = null;
        }
        const popup = document.getElementById('momentUploadFloatingPopup');
        if (popup) popup.classList.add('hidden');
        _revokeUploadPreviewUrl(activeUploadPayload);
        activeUploadPayload = null;
        activeUploadId = null;
        maxDisplayedPct = 0;
    }

    function cancelActiveUpload() {
        if (activeUploadXhr) {
            isUserCancelling = true;
            _stopProgressPolling();
            const cancelId = activeUploadId || activeUploadPayload?.uploadId;
            if (cancelId) {
                const cancelUrl = window.SDH_DATA?.momentUploadCancelUrl || '/messaging/api/moments/upload-cancel/';
                fetch(cancelUrl, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'X-CSRFToken': window.SDH_DATA?.csrfToken || '',
                        'X-Requested-With': 'XMLHttpRequest',
                        'Content-Type': 'application/json'
                    },
                    body: JSON.stringify({ upload_id: cancelId }),
                    keepalive: true
                }).catch(() => {});
            }
            activeUploadXhr.abort();
        } else {
            dismissFloatingUpload();
        }
    }

    function retryLastUpload() {
        if (activeUploadXhr || !activeUploadPayload) return;
        const freshId = _generateUploadId();
        activeUploadPayload.uploadId = freshId;
        activeUploadPayload.formData.set('upload_id', freshId);
        _showFloatingUploadPopup(activeUploadPayload);
        _startMomentUpload(activeUploadPayload);
    }

    function reopenUploadFromError() {
        if (activeUploadXhr) return;
        dismissFloatingUpload();
        document.getElementById('momentUploadModal')?.classList.remove('hidden');
    }

    async function _pollCloudProgress(uploadId, xhr) {
        if (!uploadId || progressPollInFlight || xhr !== activeUploadXhr || isUserCancelling) return;
        progressPollInFlight = true;
        try {
            const baseUrl = window.SDH_DATA?.momentUploadProgressUrl || '/messaging/api/moments/upload-progress/';
            const res = await fetch(`${baseUrl}?upload_id=${encodeURIComponent(uploadId)}`, {
                method: 'GET',
                credentials: 'same-origin',
                headers: { 'X-Requested-With': 'XMLHttpRequest' },
                cache: 'no-store'
            });
            if (!res.ok || xhr !== activeUploadXhr || isUserCancelling) return;
            const data = await res.json();
            if (!data || data.status !== 'ok' || xhr !== activeUploadXhr || isUserCancelling) return;

            const titleEl = document.getElementById('muFloatTitle');
            const subEl = document.getElementById('muFloatSubtitle');
            const sizeMetaEl = document.getElementById('muFloatSizeMeta');
            const cancelBtn = document.getElementById('muFloatCancelBtn');

            if (data.stage === 'cloud') {
                const ratio = data.total > 0
                    ? Math.min(1, Math.max(0, data.sent / data.total))
                    : Math.min(1, Math.max(0, (data.percent || 0) / 100));
                const mappedPct = Math.min(98, 45 + Math.round(ratio * 53));
                maxDisplayedPct = Math.max(maxDisplayedPct, mappedPct);
                _setFloatingRingProgress(maxDisplayedPct, 'uploading');
                if (titleEl) titleEl.textContent = 'Uploading to cloud...';
                if (sizeMetaEl && data.total > 0) {
                    sizeMetaEl.textContent = `• ${_formatUploadBytes(data.sent)} / ${_formatUploadBytes(data.total)}`;
                    sizeMetaEl.classList.remove('hidden');
                }
            } else if (data.stage === 'saving') {
                _stopProgressPolling();
                maxDisplayedPct = Math.max(maxDisplayedPct, 99);
                _setFloatingRingProgress(maxDisplayedPct, 'finalizing');
                if (titleEl) titleEl.textContent = 'Finalizing moment...';
                if (subEl) subEl.textContent = 'Saving to Moments...';
                sizeMetaEl?.classList.add('hidden');
                cancelBtn?.classList.add('hidden');
            }
        } catch (_) {
            // Keep silent on transient poll hiccups; next tick or xhr completion handles state
        } finally {
            progressPollInFlight = false;
        }
    }

    function _startProgressPolling(uploadId, xhr) {
        _stopProgressPolling();
        if (!uploadId) return;
        _pollCloudProgress(uploadId, xhr);
        progressPollTimer = setInterval(() => {
            if (xhr !== activeUploadXhr || isUserCancelling) {
                _stopProgressPolling();
                return;
            }
            _pollCloudProgress(uploadId, xhr);
        }, CLOUD_POLL_INTERVAL_MS);
    }

    function _startMomentUpload(payload) {
        const xhr = new XMLHttpRequest();
        activeUploadXhr = xhr;
        activeUploadId = payload.uploadId;
        maxDisplayedPct = 0;
        isUserCancelling = false;
        _stopProgressPolling();

        const hasCloud = !!(window.SDH_DATA?.hasCloudinary && payload.hasUploadFiles);
        const stage1MaxPct = hasCloud ? 45 : 95;

        const titleEl = document.getElementById('muFloatTitle');
        const subEl = document.getElementById('muFloatSubtitle');
        const sizeMetaEl = document.getElementById('muFloatSizeMeta');
        const cancelBtn = document.getElementById('muFloatCancelBtn');
        const closeBtn = document.getElementById('muFloatCloseBtn');

        xhr.open('POST', '/messaging/api/moments/upload/', true);
        xhr.setRequestHeader('X-CSRFToken', window.SDH_DATA.csrfToken);
        xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
        if (payload.uploadId) {
            xhr.setRequestHeader('X-Upload-Id', payload.uploadId);
        }

        xhr.upload.onprogress = function (e) {
            if (!e.lengthComputable || e.total <= 0 || isUserCancelling) return;
            const rawRatio = Math.min(1, Math.max(0, e.loaded / e.total));
            const mappedPct = Math.min(stage1MaxPct, Math.floor(rawRatio * stage1MaxPct));
            maxDisplayedPct = Math.max(maxDisplayedPct, mappedPct);
            _setFloatingRingProgress(maxDisplayedPct, 'uploading');
            if (sizeMetaEl) {
                sizeMetaEl.textContent = `• ${_formatUploadBytes(e.loaded)} / ${_formatUploadBytes(e.total)}`;
                sizeMetaEl.classList.remove('hidden');
            }
        };

        xhr.upload.onload = function () {
            if (isUserCancelling || xhr !== activeUploadXhr) return;
            if (hasCloud) {
                maxDisplayedPct = Math.max(maxDisplayedPct, 45);
                _setFloatingRingProgress(maxDisplayedPct, 'uploading');
                if (titleEl) titleEl.textContent = 'Uploading to cloud...';
                cancelBtn?.classList.remove('hidden');
                if (sizeMetaEl && payload.totalBytes > 0) {
                    sizeMetaEl.textContent = `• 0 B / ${_formatUploadBytes(payload.totalBytes)}`;
                    sizeMetaEl.classList.remove('hidden');
                }
                _startProgressPolling(payload.uploadId, xhr);
            } else {
                maxDisplayedPct = Math.max(maxDisplayedPct, 95);
                _setFloatingRingProgress(maxDisplayedPct, 'finalizing');
                if (titleEl) titleEl.textContent = 'Finalizing moment...';
                if (subEl) subEl.textContent = 'Saving to Moments...';
                sizeMetaEl?.classList.add('hidden');
                cancelBtn?.classList.add('hidden');
            }
        };

        xhr.onload = function () {
            _stopProgressPolling();
            const wasCancelled = isUserCancelling;
            activeUploadXhr = null;
            activeUploadId = null;
            isUserCancelling = false;

            if (xhr.status === 401 || (xhr.responseURL && xhr.responseURL.includes('/login/'))) {
                _showFloatingUploadError('Session expired. Redirecting to login...');
                setTimeout(() => {
                    window.location.href = '/login/?next=' + encodeURIComponent(window.location.pathname);
                }, 1200);
                return;
            }

            let json = null;
            try {
                json = JSON.parse(xhr.responseText);
            } catch (_) {}

            if (wasCancelled || xhr.status === 499 || json?.status === 'cancelled') {
                const popup = document.getElementById('momentUploadFloatingPopup');
                if (popup) popup.classList.add('hidden');
                _revokeUploadPreviewUrl(activeUploadPayload);
                activeUploadPayload = null;
                window.SDH?.Chat?.showToast?.('Moment upload cancelled.', 'info');
                return;
            }

            if (xhr.status >= 200 && xhr.status < 300 && json && json.status === 'ok') {
                maxDisplayedPct = 100;
                _setFloatingRingProgress(100, 'success');
                if (titleEl) titleEl.textContent = 'Moment shared! ✨';
                if (subEl) {
                    subEl.classList.remove('whitespace-normal', 'break-words', 'line-clamp-2');
                    subEl.classList.add('truncate');
                    subEl.textContent = 'Live in Moments';
                }
                sizeMetaEl?.classList.add('hidden');
                cancelBtn?.classList.add('hidden');
                closeBtn?.classList.remove('hidden');

                handleNewMomentEvent(json.moment);
                setTimeout(() => fetchMoments(), 2000);
                _resetUploadFormFields();

                floatAutoCloseTimer = setTimeout(() => {
                    dismissFloatingUpload();
                }, 2000);
            } else {
                const errText = (json && json.error) || `Upload failed (${xhr.status || 'error'})`;
                _showFloatingUploadError(errText);
            }
        };

        xhr.onerror = function () {
            _stopProgressPolling();
            activeUploadXhr = null;
            activeUploadId = null;
            isUserCancelling = false;
            _showFloatingUploadError('Network error. Check your connection.');
        };

        xhr.onabort = function () {
            _stopProgressPolling();
            activeUploadXhr = null;
            activeUploadId = null;
            isUserCancelling = false;
            const popup = document.getElementById('momentUploadFloatingPopup');
            if (popup) popup.classList.add('hidden');
            _revokeUploadPreviewUrl(activeUploadPayload);
            activeUploadPayload = null;
            window.SDH?.Chat?.showToast?.('Moment upload cancelled.', 'info');
        };

        xhr.send(payload.formData);
    }

    function uploadMoment() {
        if (activeUploadXhr) {
            window.SDH?.Chat?.showToast?.('A moment upload is already in progress.', 'info');
            return;
        }

        const type = document.getElementById('muType').value;
        const caption = document.getElementById('muCaption').value;
        const textContent = document.getElementById('muTextContent').value;
        const fileInput = document.getElementById('muFile');
        const songInput = document.getElementById('muSongFile');
        const spotifyId = document.getElementById('muSpotifyId').value;
        const spotifyInfo = document.getElementById('muSpotifyInfo').value;

        const mediaFile = (fileInput && fileInput.files && fileInput.files[0]) || null;
        const songFile = (songInput && songInput.files && songInput.files[0]) || null;

        if (type === 'text') {
            if (!textContent.trim()) {
                _notifyUploadWarning('Please write some text for your moment.');
                document.getElementById('muTextContent')?.focus();
                return;
            }
        } else {
            if (!mediaFile) {
                _notifyUploadWarning('Please select a photo or video file first.');
                return;
            }
            if (mediaFile.size > MAX_MOMENT_MEDIA_BYTES) {
                _notifyUploadWarning('Media file exceeds the 15 MB limit.');
                return;
            }
        }

        if (songFile && songFile.size > MAX_MOMENT_AUDIO_BYTES) {
            _notifyUploadWarning('Soundtrack file exceeds the 5 MB limit.');
            return;
        }

        const uploadId = _generateUploadId();
        const formData = new FormData();
        formData.append('upload_id', uploadId);
        formData.append('moment_type', type);
        formData.append('caption', caption);

        // Include status privacy settings
        const privacyType = uploadPrivacyType || privacySettings.privacy_type;
        const customIds = uploadCustomUserIds !== null ? uploadCustomUserIds : privacySettings.custom_user_ids;
        formData.append('privacy_type', privacyType);
        formData.append('privacy_user_ids', JSON.stringify(customIds));

        if (type === 'text') {
            formData.append('text_content', textContent);
        } else if (mediaFile) {
            formData.append('media', mediaFile);
        }

        if (songFile) {
            formData.append('song_file', songFile);
        }
        if (spotifyId) {
            formData.append('spotify_track_id', spotifyId);
            formData.append('spotify_track_info', spotifyInfo);
        }

        _revokeUploadPreviewUrl(activeUploadPayload);
        const previewUrl = mediaFile ? URL.createObjectURL(mediaFile) : null;
        const totalBytes = (mediaFile ? mediaFile.size : 0) + (songFile ? songFile.size : 0);
        const labelName = mediaFile
            ? mediaFile.name
            : (textContent.trim().slice(0, 32) || 'Text moment');

        activeUploadPayload = {
            uploadId,
            formData,
            type,
            labelName,
            previewUrl,
            isVideo: type === 'video' || !!(mediaFile && mediaFile.type.startsWith('video/')),
            hasUploadFiles: !!(mediaFile || songFile),
            totalBytes
        };

        // Close modal immediately so the user can keep chatting while uploading
        document.getElementById('momentUploadModal')?.classList.add('hidden');
        const btn = document.getElementById('muSubmitBtn');
        if (btn) {
            btn.disabled = false;
            btn.innerText = 'Share';
        }

        _showFloatingUploadPopup(activeUploadPayload);
        _startMomentUpload(activeUploadPayload);
    }

    // ─── VIEWER ───────────────────────────────────────────────────────────────

    function openViewer(userId) {
        currentUserId = parseInt(userId, 10);
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(userId));
        if (!userGroup) return;

        // Find first unseen
        let startIndex = userGroup.moments.findIndex(m => !isSeen(m));
        currentMomentIndex = startIndex === -1 ? 0 : startIndex;

        const modal = document.getElementById('momentsViewerModal');
        if (!modal) return;
        modal.classList.remove('hidden');
        modal.classList.add('flex');
        _initMentionInputs();
        playMoment();

        // Sync fresh viewer counts/lists from server when opening own story
        if (String(currentUserId) === String(window.SDH_DATA?.currentUserId || '')) {
            fetchMoments();
        }
    }

    function _clearPlaybackTimers() {
        clearTimeout(progressTimer);
        progressTimer = null;
        clearInterval(countdownTimer);
        countdownTimer = null;
    }

    function _resetReplyDraft() {
        isSendingReply = false;
        const replyInput = document.getElementById('mvReplyInput');
        if (replyInput) {
            replyInput.value = '';
            if (document.activeElement === replyInput) replyInput.blur();
        }
        document.getElementById('mvReplySendBtn')?.classList.add('hidden');
    }

    function _resetPauseState() {
        _clearPlaybackTimers();
        activePauseReasons.clear();
        isMomentPaused = false;
        momentElapsedMs = 0;
        momentRunStartedAt = 0;
        momentTotalMs = MOMENT_DURATION;
    }

    function pauseMoment(reason = 'manual') {
        if (!currentUserId) return;
        activePauseReasons.add(reason);
        if (isMomentPaused) return;
        isMomentPaused = true;

        if (momentRunStartedAt > 0) {
            momentElapsedMs = Math.min(momentTotalMs, momentElapsedMs + Math.max(0, performance.now() - momentRunStartedAt));
            momentRunStartedAt = 0;
        }

        const vid = document.getElementById('mvVideo');
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        const activeMoment = userGroup?.moments?.[currentMomentIndex];
        const hasAudio = !!(activeMoment && (activeMoment.song_url || activeMoment.spotify_track_info?.preview_url));
        if (vid && !vid.classList.contains('hidden') && !hasAudio && vid.readyState >= 1) {
            momentElapsedMs = Math.max(momentElapsedMs, vid.currentTime * 1000);
        }

        _clearPlaybackTimers();

        const activeBar = document.querySelector('#momentProgressContainer .moment-bar.active');
        if (activeBar) activeBar.classList.add('paused');

        if (vid && !vid.classList.contains('hidden') && !vid.paused) {
            vid.pause();
        }
        if (currentAudio && !currentAudio.paused) {
            currentAudio.pause();
        }
    }

    function resumeMoment(reason = null) {
        if (reason) activePauseReasons.delete(reason);
        if (!currentUserId || !isMomentPaused) return;
        if (activePauseReasons.size > 0 || isEditingCaption) return;

        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup || currentMomentIndex >= userGroup.moments.length) return;
        const moment = userGroup.moments[currentMomentIndex];

        const vid = document.getElementById('mvVideo');
        const hasActiveVideo = moment.moment_type === 'video' && vid && !vid.classList.contains('hidden');
        const audioUrl = moment.song_url || (moment.spotify_track_info && moment.spotify_track_info.preview_url);

        if (hasActiveVideo && !audioUrl && !isNaN(vid.duration) && vid.duration > 0) {
            momentTotalMs = Math.min(vid.duration * 1000, MOMENT_DURATION);
        }

        const remainingMs = Math.max(0, momentTotalMs - momentElapsedMs);
        if (remainingMs <= 80 && (!hasActiveVideo || vid.ended)) {
            isMomentPaused = false;
            nextMoment();
            return;
        }

        isMomentPaused = false;
        momentRunStartedAt = performance.now();

        const activeBar = document.querySelector('#momentProgressContainer .moment-bar.active');
        if (activeBar) {
            if (!hasActiveVideo || audioUrl || (!isNaN(vid.duration) && vid.duration > 0)) {
                activeBar.classList.add('ready');
            }
            activeBar.classList.remove('paused');
        }

        if (hasActiveVideo && vid.paused) {
            vid.play().catch(e => console.warn('Video resume prevented:', e));
        }
        if (currentAudio && currentAudio.paused) {
            currentAudio.play().catch(e => console.warn('Audio resume prevented:', e));
        }

        if (!hasActiveVideo || audioUrl || (!isNaN(vid.duration) && vid.duration > 0)) {
            const safeRemaining = Math.max(250, remainingMs);
            startCountdown(safeRemaining);
            progressTimer = setTimeout(nextMoment, safeRemaining);
        }
    }

    function _hideVideoOverlays() {
        document.getElementById('mvVideoLoadingBadge')?.classList.add('hidden');
        document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
        document.getElementById('mvVideoMuteBtn')?.classList.add('hidden');
    }

    function _resetMediaElements() {
        _hideVideoOverlays();
        const img = document.getElementById('mvImage');
        if (img) {
            img.onload = null;
            img.onerror = null;
            img.removeAttribute('src');
            img.classList.add('hidden');
        }
        const vid = document.getElementById('mvVideo');
        if (vid) {
            vid.onloadedmetadata = null;
            vid.oncanplay = null;
            vid.onplaying = null;
            vid.onwaiting = null;
            vid.ontimeupdate = null;
            vid.onended = null;
            vid.onerror = null;
            vid.pause();
            vid.removeAttribute('src');
            vid.load();
            vid.classList.add('hidden');
        }
        const txt = document.getElementById('mvText');
        if (txt) txt.classList.add('hidden');
    }

    function _syncVideoMuteButton(isMuted, showWhenUnmuted = false) {
        const btn = document.getElementById('mvVideoMuteBtn');
        if (!btn) return;
        if (!isMuted && !showWhenUnmuted) {
            btn.classList.add('hidden');
            return;
        }
        btn.classList.remove('hidden');
        const iconEl = btn.querySelector('.mv-mute-icon');
        const textEl = btn.querySelector('.mv-mute-label');
        if (iconEl) iconEl.textContent = isMuted ? '🔇' : '🔊';
        if (textEl) textEl.textContent = isMuted ? 'Tap for sound' : 'Sound on';
    }

    async function _attemptVideoPlayback(vid, hasSoundtrack) {
        if (!vid || isMomentPaused) return;
        vid.muted = !!hasSoundtrack;
        try {
            await vid.play();
            if (!hasSoundtrack) _syncVideoMuteButton(false, false);
            document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
        } catch (err) {
            if (isMomentPaused) return;
            if (!hasSoundtrack && !vid.muted) {
                vid.muted = true;
                try {
                    await vid.play();
                    _syncVideoMuteButton(true);
                    document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
                    return;
                } catch (_) {}
            }
            document.getElementById('mvVideoLoadingBadge')?.classList.add('hidden');
            document.getElementById('mvVideoPlayBtn')?.classList.remove('hidden');
            pauseMoment('autoplay_blocked');
        }
    }

    async function manualPlayVideo() {
        const vid = document.getElementById('mvVideo');
        if (!vid) return;
        document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
        const userGroup = momentsData.find(g => String(g.user_id) === String(currentUserId));
        const activeMoment = userGroup?.moments?.[currentMomentIndex];
        const hasSoundtrack = !!(activeMoment && (activeMoment.song_url || activeMoment.spotify_track_info?.preview_url));
        vid.muted = !!hasSoundtrack;
        try {
            await vid.play();
            if (!hasSoundtrack) _syncVideoMuteButton(false, true);
        } catch (_) {
            vid.muted = true;
            try {
                await vid.play();
                if (!hasSoundtrack) _syncVideoMuteButton(true);
            } catch (err2) {
                console.warn('Manual video playback failed:', err2);
                document.getElementById('mvVideoPlayBtn')?.classList.remove('hidden');
                return;
            }
        }
        resumeMoment('autoplay_blocked');
    }

    function toggleVideoMute() {
        const vid = document.getElementById('mvVideo');
        if (!vid) return;
        vid.muted = !vid.muted;
        _syncVideoMuteButton(vid.muted, true);
        if (vid.paused && !isMomentPaused) {
            vid.play().catch(() => {});
        }
    }

    function closeViewer() {
        document.getElementById('momentsViewerModal').classList.add('hidden');
        document.getElementById('momentsViewerModal').classList.remove('flex');
        _resetPauseState();
        _resetReplyDraft();
        cancelCaptionEditor(false);
        _resetMediaElements();
        
        if (currentAudio) {
            currentAudio.pause();
            currentAudio = null;
        }

        currentUserId = null;
        renderTray(); // Update seen rings
    }

    function startCountdown(totalMs) {
        clearInterval(countdownTimer);
        const countdownEl = document.getElementById('mvCountdownText');
        if (!countdownEl) return;
        let remaining = Math.max(1, Math.round(totalMs / 1000));
        countdownEl.innerText = `${remaining}s`;

        countdownTimer = setInterval(() => {
            remaining--;
            if (remaining >= 0) {
                if (countdownEl) countdownEl.innerText = `${remaining}s`;
            } else {
                clearInterval(countdownTimer);
            }
        }, 1000);
    }

    function playMoment() {
        _resetPauseState();
        _resetReplyDraft();
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup || currentMomentIndex >= userGroup.moments.length) {
            // Reached end for this user, try next user
            moveToNextUser();
            return;
        }

        const moment = userGroup.moments[currentMomentIndex];

        // Hide error card if previously shown
        const errCard = document.getElementById('mvImageErrorCard');
        if (errCard) errCard.classList.add('hidden');

        // Update Header
        const defaultAvatar = getSvgAvatar(userGroup.username);
        const isSelf = String(userGroup.user_id) === String(window.SDH_DATA?.currentUserId) || userGroup.username === window.SDH_DATA?.currentUser;
        const avatarUrl = userGroup.avatar_url || (isSelf ? window.SDH_DATA?.currentUserAvatar : null) || (moment.moment_type === 'image' ? moment.media_url : null) || defaultAvatar;
        const mvAvatarEl = document.getElementById('mvAvatar');
        if (mvAvatarEl) {
            mvAvatarEl.src = avatarUrl;
            mvAvatarEl.onerror = function() {
                this.onerror = null;
                this.src = defaultAvatar;
            };
        }
        document.getElementById('mvUsername').innerText = isSelf ? `${userGroup.username} (You)` : userGroup.username;
        document.getElementById('mvTime').innerText = new Date(moment.timestamp).toLocaleTimeString([], {hour: '2-digit', minute:'2-digit'});

        // Show/Hide Delete, Views buttons, and Owner vs Viewer bottom bars
        const isMine = isSelf;
        document.getElementById('mvDeleteBtn').classList.toggle('hidden', !isMine);
        
        const viewsBtn = document.getElementById('mvViewsBtn');
        viewsBtn.classList.toggle('hidden', !isMine);
        if (isMine) {
            moment.viewers = moment.viewers || [];
            document.getElementById('mvViewsCount').innerText = _buildMergedViewersList(moment).length;
        }

        // Toggle owner bar (Caption Edit) vs viewer bar (Emojis & Reply)
        const interactionBar = document.getElementById('mvInteractionBar');
        const ownerBar = document.getElementById('mvOwnerBar');
        if (interactionBar) interactionBar.classList.toggle('hidden', isMine);
        if (ownerBar) {
            ownerBar.classList.toggle('hidden', !isMine);
            cancelCaptionEditor(false);
            const editBtnText = document.getElementById('mvEditCaptionBtnText');
            if (editBtnText) {
                editBtnText.innerText = moment.caption ? 'Edit Caption' : 'Add Caption';
            }
        }

        // Send view API for others' stories and commit seen state after confirmation;
        // for owner preview, mark seen immediately so owner's tray transitions saffron -> grey.
        if (isMine) {
            markViewed(moment);
        } else if (!isSeen(moment)) {
            const viewKey = _momentSeenKey(moment);
            if (!pendingViewRequests.has(viewKey)) {
                pendingViewRequests.add(viewKey);
                fetch(`/messaging/api/moments/${moment.id}/view/`, {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                        'X-CSRFToken': window.SDH_DATA.csrfToken
                    }
                })
                .then(res => {
                    if (res.ok) {
                        markViewed(moment);
                        renderTray();
                    }
                })
                .catch(e => console.error("Failed to track view", e))
                .finally(() => pendingViewRequests.delete(viewKey));
            }
        }

        // Update Progress Bars
        const progressContainer = document.getElementById('momentProgressContainer');
        progressContainer.innerHTML = '';
        userGroup.moments.forEach((m, idx) => {
            let stateClass = '';
            if (idx < currentMomentIndex) stateClass = 'completed';
            else if (idx === currentMomentIndex) stateClass = 'active';
            
            progressContainer.insertAdjacentHTML('beforeend', `
                <div class="moment-bar ${stateClass}">
                    <div class="moment-bar-fill"></div>
                </div>
            `);
        });

        // Set Media
        _resetMediaElements();
        const img = document.getElementById('mvImage');
        const vid = document.getElementById('mvVideo');
        const txt = document.getElementById('mvText');
        const caption = document.getElementById('mvCaption');
        if (window.SDH?.Mentions?.format) {
            caption.innerHTML = window.SDH.Mentions.format(moment.caption || '');
        } else {
            caption.innerText = moment.caption || '';
        }
        if (isMine) {
            caption.classList.add('cursor-pointer');
            caption.title = 'Click to edit caption';
            caption.onclick = () => openCaptionEditor();
        } else {
            caption.classList.remove('cursor-pointer');
            caption.title = '';
            caption.onclick = null;
        }
        
        // Reset active bar animation duration
        const activeBar = progressContainer.querySelector('.moment-bar.active');
        const activeBarFill = activeBar ? activeBar.querySelector('.moment-bar-fill') : null;

        const stOverlay = document.getElementById('mvSoundtrackOverlay');
        stOverlay.classList.add('hidden');
        
        if (currentAudio) {
            currentAudio.pause();
            currentAudio = null;
        }

        let audioUrl = moment.song_url;
        let trackInfo = moment.spotify_track_info;
        
        if (trackInfo && trackInfo.preview_url) {
            audioUrl = trackInfo.preview_url;
        }

        let audioDuration = MOMENT_DURATION; // Default 30s

        if (audioUrl) {
            currentAudio = new Audio(audioUrl);
            currentAudio.play().catch(e => {
                console.warn('Autoplay prevented:', e);
            });
            
            stOverlay.classList.remove('hidden');
            if (trackInfo) {
                document.getElementById('mvSoundtrackArt').src = trackInfo.album_art || '';
                document.getElementById('mvSoundtrackTitle').innerText = trackInfo.title;
                document.getElementById('mvSoundtrackArtist').innerText = trackInfo.artist;
            } else {
                document.getElementById('mvSoundtrackArt').src = 'https://ui-avatars.com/api/?name=🎵&background=random';
                document.getElementById('mvSoundtrackTitle').innerText = 'Uploaded Audio';
                document.getElementById('mvSoundtrackArtist').innerText = 'Custom Soundtrack';
            }
            
            // Limit audio to 30s to match story standard
            audioDuration = 30000;
        }

        const displayDuration = audioUrl ? audioDuration : MOMENT_DURATION; // 30,000ms = 30s

        // Reset Media Container background
        const mediaContainer = document.getElementById('mvMediaContainer');
        if (mediaContainer) {
            mediaContainer.style.background = '';
        }

        if (moment.storage_deleted) {
            img.classList.add('hidden');
            vid.classList.add('hidden');
            vid.pause();
            vid.removeAttribute('src');
            if (currentAudio && !currentAudio.paused) currentAudio.pause();
            const notice = moment.storage_deleted_message ||
                `This ${moment.moment_type === 'video' ? 'video' : 'image'} has been deleted by developer/admin due to storage shortage.`;
            pauseMoment('storage_deleted');
            _showMomentErrorCard(moment, { isStorageDeleted: true, notice });
            window.SDH?.Chat?.showToast?.(notice, 'warning');
            return;
        }

        if (moment.moment_type === 'image') {
            if (mediaContainer) mediaContainer.style.background = '';
            if (!moment.media_url) {
                img.classList.add('hidden');
                _handleMomentMediaLoadError(moment, isMine, 'Could not load this story image.');
            } else {
                img.onload = function() {
                    const errCard = document.getElementById('mvImageErrorCard');
                    if (errCard) errCard.classList.add('hidden');
                    this.classList.remove('hidden');
                };
                img.onerror = function() {
                    console.error("Failed to load moment image:", moment.media_url);
                    this.classList.add('hidden');
                    _handleMomentMediaLoadError(moment, isMine, 'Could not load this story image.');
                };
                img.src = moment.media_url;
            }
            if (activeBarFill) activeBarFill.style.animationDuration = `${displayDuration}ms`;
            if (activeBar) activeBar.classList.add('ready');
            momentTotalMs = displayDuration;
            momentElapsedMs = 0;
            momentRunStartedAt = performance.now();
            startCountdown(displayDuration);
            progressTimer = setTimeout(nextMoment, displayDuration);
        } else if (moment.moment_type === 'text') {
            if (window.SDH?.Mentions?.format) {
                txt.innerHTML = window.SDH.Mentions.format(moment.text_content || '');
            } else {
                txt.innerText = moment.text_content || '';
            }
            txt.classList.remove('hidden');
            document.getElementById('mvMediaContainer').style.background = `linear-gradient(135deg, hsl(${Math.random()*360}, 70%, 50%), hsl(${Math.random()*360}, 70%, 30%))`;
            if (activeBarFill) activeBarFill.style.animationDuration = `${displayDuration}ms`;
            if (activeBar) activeBar.classList.add('ready');
            momentTotalMs = displayDuration;
            momentElapsedMs = 0;
            momentRunStartedAt = performance.now();
            startCountdown(displayDuration);
            progressTimer = setTimeout(nextMoment, displayDuration);
        } else if (moment.moment_type === 'video') {
            if (!moment.media_url) {
                vid.classList.add('hidden');
                _handleMomentMediaLoadError(moment, isMine, 'This story video is temporarily unavailable.');
                return;
            }

            const loadBadge = document.getElementById('mvVideoLoadingBadge');
            if (loadBadge) loadBadge.classList.remove('hidden');

            // Mute video if we have a soundtrack overriding it
            vid.muted = !!audioUrl;

            // Set up handlers before setting src to avoid race conditions
            vid.onloadedmetadata = () => {
                let duration = Math.min((vid.duration * 1000) || MOMENT_DURATION, 30000); // 30s limit
                if (audioUrl) duration = audioDuration; // Audio duration takes precedence
                momentTotalMs = duration;
                momentElapsedMs = 0;
                if (activeBarFill) activeBarFill.style.animationDuration = `${duration}ms`;

                if (isMomentPaused) {
                    if (activeBar) activeBar.classList.add('paused', 'ready');
                    if (!vid.paused) vid.pause();
                    _clearPlaybackTimers();
                    return;
                }

                if (activeBar) activeBar.classList.add('ready');
                momentRunStartedAt = performance.now();
                clearTimeout(progressTimer);
                startCountdown(duration);
                progressTimer = setTimeout(nextMoment, duration);
            };

            vid.oncanplay = () => {
                loadBadge?.classList.add('hidden');
            };

            vid.onplaying = () => {
                loadBadge?.classList.add('hidden');
                document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
            };

            vid.onwaiting = () => {
                if (!isMomentPaused) loadBadge?.classList.remove('hidden');
            };

            vid.ontimeupdate = () => {
                // Enforce strict 30 second limit on video playback
                if (!isMomentPaused && !audioUrl && vid.currentTime >= 30.0) {
                    _clearPlaybackTimers();
                    nextMoment();
                }
            };

            vid.onended = () => {
                // If there's no custom soundtrack overriding, go to next moment immediately
                if (!audioUrl) {
                    _clearPlaybackTimers();
                    nextMoment();
                }
            };

            vid.onerror = () => {
                loadBadge?.classList.add('hidden');
                document.getElementById('mvVideoPlayBtn')?.classList.add('hidden');
                console.error("Failed to load moment video:", moment.media_url);
                vid.classList.add('hidden');
                _handleMomentMediaLoadError(moment, isMine, 'Could not play this story video.');
            };

            vid.src = moment.media_url;
            vid.classList.remove('hidden');
            vid.load();

            if (!isMomentPaused) {
                _attemptVideoPlayback(vid, !!audioUrl);
            }
        }
    }

    function _showMomentErrorCard(moment, { isStorageDeleted = false, isMine = false, notice = '' } = {}) {
        const errCard = document.getElementById('mvImageErrorCard');
        if (!errCard) return;
        const iconEl = document.getElementById('mvErrorCardIcon');
        const titleEl = document.getElementById('mvErrorCardTitle');
        const descEl = document.getElementById('mvErrorCardDesc');
        const retryBtn = document.getElementById('mvErrorRetryBtn');
        const nextBtn = document.getElementById('mvErrorNextBtn');

        if (isStorageDeleted) {
            if (iconEl) iconEl.textContent = '⚠️';
            if (titleEl) titleEl.textContent = moment?.moment_type === 'video' ? 'Video Deleted' : 'Media Deleted';
            if (descEl) {
                descEl.textContent = notice || `This ${moment?.moment_type === 'video' ? 'video' : 'image'} has been deleted by developer/admin due to storage shortage.`;
            }
            retryBtn?.classList.add('hidden');
            nextBtn?.classList.remove('hidden');
        } else {
            if (iconEl) iconEl.textContent = moment?.moment_type === 'video' ? '🎬' : '🖼️';
            if (titleEl) titleEl.textContent = 'Media Unavailable';
            if (descEl) {
                descEl.textContent = isMine
                    ? 'Your story media expired or server container restarted. Tap + to upload a fresh story.'
                    : (notice || 'Could not load this story media.');
            }
            retryBtn?.classList.remove('hidden');
            nextBtn?.classList.add('hidden');
        }
        errCard.classList.remove('hidden');
    }

    async function _handleMomentMediaLoadError(moment, isMine, fallbackText) {
        pauseMoment('storage_deleted');
        try {
            const res = await fetch(`/messaging/api/moments/${moment.id}/verify-media/`, {
                method: 'POST',
                credentials: 'same-origin',
                headers: {
                    'X-CSRFToken': window.SDH_DATA?.csrfToken || '',
                    'X-Requested-With': 'XMLHttpRequest',
                },
            });
            if (res.ok) {
                const json = await res.json();
                if (json && json.storage_deleted) {
                    moment.storage_deleted = true;
                    moment.media_url = null;
                    moment.storage_deleted_message = json.notice;
                    if (currentUserId && String(currentUserId) === String(moment.user_id || currentUserId)) {
                        const ug = momentsData.find(g => String(g.user_id) === String(currentUserId));
                        const cur = ug?.moments?.[currentMomentIndex];
                        if (cur && String(cur.id) === String(moment.id)) {
                            _showMomentErrorCard(moment, { isStorageDeleted: true, notice: json.notice });
                            window.SDH?.Chat?.showToast?.(json.notice, 'warning');
                        }
                    }
                    return;
                }
            }
        } catch (_) {}

        if (currentUserId) {
            const ug = momentsData.find(g => String(g.user_id) === String(currentUserId));
            const cur = ug?.moments?.[currentMomentIndex];
            if (cur && String(cur.id) === String(moment.id)) {
                _showMomentErrorCard(moment, { isStorageDeleted: false, isMine, notice: fallbackText });
            }
        }
    }

    function handleMomentStorageDeletedEvent(data) {
        if (!data || !data.moment_id) return;
        const uid = data.user_id;
        const mid = data.moment_id;
        const kind = data.media_kind || 'video';
        const notice = data.notice || `This ${kind} has been deleted by developer/admin due to storage shortage.`;

        momentsData.forEach(group => {
            if (!uid || String(group.user_id) === String(uid)) {
                const m = (group.moments || []).find(item => String(item.id) === String(mid));
                if (m) {
                    m.media_url = null;
                    m.storage_deleted = true;
                    m.storage_deleted_message = notice;
                }
            }
        });

        window.SDH?.Chat?.showToast?.(notice, 'warning');

        if (currentUserId && (!uid || String(currentUserId) === String(uid))) {
            const ug = momentsData.find(g => String(g.user_id) === String(currentUserId));
            const active = ug?.moments?.[currentMomentIndex];
            if (active && String(active.id) === String(mid)) {
                const vid = document.getElementById('mvVideo');
                const img = document.getElementById('mvImage');
                if (vid) { vid.pause(); vid.classList.add('hidden'); }
                if (img) img.classList.add('hidden');
                if (currentAudio && !currentAudio.paused) currentAudio.pause();
                pauseMoment('storage_deleted');
                _showMomentErrorCard(active, { isStorageDeleted: true, notice });
            }
        }
    }

    function moveToNextUser() {
        const currentIndex = momentsData.findIndex(g => g.user_id === currentUserId);
        if (currentIndex !== -1 && currentIndex + 1 < momentsData.length) {
            openViewer(momentsData[currentIndex + 1].user_id);
        } else {
            closeViewer();
        }
    }

    function moveToPrevUser() {
        const currentIndex = momentsData.findIndex(g => g.user_id === currentUserId);
        if (currentIndex > 0) {
            openViewer(momentsData[currentIndex - 1].user_id);
        } else {
            // First user, first moment -> just restart
            currentMomentIndex = 0;
            playMoment();
        }
    }

    function nextMoment() {
        currentMomentIndex++;
        playMoment();
    }

    function prevMoment() {
        if (currentMomentIndex > 0) {
            currentMomentIndex--;
            playMoment();
        } else {
            moveToPrevUser();
        }
    }

    function _buildMergedViewersList(moment) {
        const merged = [...(moment?.viewers || [])];
        const reactions = moment?.reactions || [];
        reactions.forEach(r => {
            if (!merged.some(v => String(v.id) === String(r.user_id))) {
                merged.push({
                    id: r.user_id,
                    username: r.username,
                    avatar: r.avatar
                });
            }
        });
        return merged;
    }

    function _renderViewsList(moment) {
        const list = document.getElementById('mvViewsList');
        if (!list) return;
        list.innerHTML = '';

        const viewers = _buildMergedViewersList(moment);
        const reactions = moment?.reactions || [];

        if (viewers.length > 0) {
            viewers.forEach(v => {
                const reaction = reactions.find(r => String(r.user_id) === String(v.id));
                const row = document.createElement('div');
                row.className = 'flex items-center justify-between p-2 hover:bg-divine-surface rounded-xl cursor-default transition-colors';

                const left = document.createElement('div');
                left.className = 'flex items-center gap-3 min-w-0';

                const avatar = document.createElement('img');
                avatar.src = v.avatar || getSvgAvatar(v.username);
                avatar.className = 'w-10 h-10 rounded-full border border-divine-border object-cover shrink-0';
                avatar.onerror = () => { avatar.onerror = null; avatar.src = getSvgAvatar(v.username); };

                const nameEl = document.createElement('span');
                nameEl.className = 'text-sm font-semibold text-divine-text truncate';
                nameEl.textContent = v.username;

                left.appendChild(avatar);
                left.appendChild(nameEl);
                row.appendChild(left);

                if (reaction) {
                    const badge = document.createElement('span');
                    badge.className = 'text-sm bg-divine-surface px-2.5 py-0.5 rounded-full border border-divine-border shadow-sm animate-bounce shrink-0';
                    badge.title = `Reacted ${reaction.emoji}`;
                    badge.textContent = reaction.emoji;
                    row.appendChild(badge);
                }

                list.appendChild(row);
            });
        } else {
            list.innerHTML = '<p class="text-center text-divine-muted text-xs mt-10">No views yet.</p>';
        }
    }

    function showViews() {
        const userGroup = momentsData.find(g => String(g.user_id) === String(currentUserId));
        if (!userGroup) return;
        const moment = userGroup.moments[currentMomentIndex];
        if (!moment) return;

        pauseMoment('views');
        _renderViewsList(moment);

        const overlay = document.getElementById('mvViewsOverlay');
        overlay.classList.remove('hidden');
        // Trigger reflow
        void overlay.offsetWidth;
        document.getElementById('mvViewsPanel').classList.remove('translate-y-full');

        // Refresh latest viewers from backend in case any WS notification was missed
        fetchMoments();
    }

    function hideViews() {
        document.getElementById('mvViewsPanel').classList.add('translate-y-full');
        setTimeout(() => {
            document.getElementById('mvViewsOverlay').classList.add('hidden');
            resumeMoment('views');
        }, 300);
    }

    async function deleteCurrentMoment() {
        if (!confirm('Delete this moment?')) return;
        const userGroup = momentsData.find(g => g.user_id === currentUserId);
        if (!userGroup) return;
        const moment = userGroup.moments[currentMomentIndex];

        try {
            const res = await fetch(`/messaging/api/moments/${moment.id}/`, {
                method: 'POST', // Django view expects POST or DELETE. We used require_POST in view
                headers: {
                    'X-CSRFToken': window.SDH_DATA.csrfToken
                }
            });
            if (res.ok) {
                // Deletion handled via WebSocket event locally, but we can fast-track
                handleDeleteMomentEvent(currentUserId, moment.id);
            }
        } catch(e) {
            console.error(e);
        }
    }

    // ─── INTERACTIONS ────────────────────────────────────────────────────────

    async function sendReaction(emoji) {
        const userGroup = momentsData.find(g => g.user_id === currentUserId);
        if (!userGroup) return;
        
        // Don't send to self
        if (userGroup.username === window.SDH_DATA.currentUser) return;

        const moment = userGroup.moments[currentMomentIndex];

        // Save reaction in backend DB
        const formData = new FormData();
        formData.append('emoji', emoji);
        fetch(`/messaging/api/moments/${moment.id}/react/`, {
            method: 'POST',
            headers: {
                'X-CSRFToken': window.SDH_DATA.csrfToken
            },
            body: formData
        }).catch(e => console.error("Failed to save reaction", e));
        
        // Show floating emoji animation (premium touch)
        const floater = document.createElement('div');
        floater.innerText = emoji;
        floater.className = 'fixed bottom-20 left-1/2 text-6xl animate-float-up pointer-events-none z-[100]';
        document.body.appendChild(floater);
        setTimeout(() => floater.remove(), 1500);
        
        // Pause moment briefly without resetting progress (keep paused if already composing a reply)
        if (!activePauseReasons.has('reply') && !isEditingCaption) {
            pauseMoment('reaction');
            setTimeout(() => resumeMoment('reaction'), 900);
        }
    }

    async function sendReply() {
        const input = document.getElementById('mvReplyInput');
        const text = input ? input.value.trim() : '';
        if (!text || isSendingReply) return;

        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup) return;

        if (userGroup.username === window.SDH_DATA.currentUser) {
            input.value = '';
            document.getElementById('mvReplySendBtn')?.classList.add('hidden');
            return;
        }

        const moment = userGroup.moments[currentMomentIndex];
        isSendingReply = true;
        pauseMoment('reply');
        const sendBtn = document.getElementById('mvReplySendBtn');
        if (sendBtn) sendBtn.disabled = true;

        try {
            const ok = await sendDirectMessage(userGroup.username, text, moment.id);
            if (ok) {
                input.value = '';
                sendBtn?.classList.add('hidden');

                // Toast
                const floater = document.createElement('div');
                floater.innerText = "Reply Sent ✓";
                floater.className = 'fixed top-20 left-1/2 -translate-x-1/2 bg-white text-black px-4 py-2 rounded-full font-bold shadow-2xl animate-float-up z-[100]';
                document.body.appendChild(floater);
                setTimeout(() => floater.remove(), 2000);

                if (document.activeElement === input) input.blur();
                resumeMoment('reply');
            } else {
                window.SDH?.Chat?.showToast?.('Failed to send reply. Please try again.', 'error');
            }
        } finally {
            isSendingReply = false;
            if (sendBtn) sendBtn.disabled = false;
        }
    }

    async function sendDirectMessage(username, text, momentId) {
        try {
            const payload = {
                receiver: username,
                message: text,
                message_type: 'text'
            };
            if (momentId) {
                payload.moment_id = momentId;
            }
            const res = await fetch('/messaging/api/save/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': window.SDH_DATA.csrfToken
                },
                body: JSON.stringify(payload)
            });
            return !!res.ok;
        } catch (e) {
            console.error("Failed to send reply", e);
            return false;
        }
    }

    function showSoundtrackUnavailable() {
        if (window.SDH?.showComingSoon) {
            window.SDH.showComingSoon('Soundtrack integration');
        } else {
            const msg = "This feature is coming soon.";
            const floater = document.createElement('div');
            floater.innerText = msg;
            floater.className = 'fixed bottom-12 left-1/2 -translate-x-1/2 bg-divine-card border border-divine-gold/30 text-divine-gold px-6 py-3 rounded-xl shadow-2xl animate-toast z-[100] text-sm font-medium text-center max-w-sm';
            document.body.appendChild(floater);
            setTimeout(() => floater.remove(), 3000);
        }
    }

    function retryCurrentMedia() {
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup) return;
        const moment = userGroup.moments[currentMomentIndex];
        if (!moment) return;
        const errCard = document.getElementById('mvImageErrorCard');
        if (errCard) errCard.classList.add('hidden');
        if (moment.moment_type === 'image') {
            const img = document.getElementById('mvImage');
            if (img && moment.media_url) {
                const buster = (moment.media_url.includes('?') ? '&' : '?') + 't=' + Date.now();
                img.src = moment.media_url + buster;
            } else {
                fetchMoments().then(() => playMoment());
            }
        } else if (moment.moment_type === 'video') {
            if (moment.media_url) {
                playMoment();
            } else {
                fetchMoments().then(() => playMoment());
            }
        }
    }

    // ─── CAPTION EDITING (FOR STORY OWNER) ────────────────────────────────────

    function openCaptionEditor() {
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup) return;
        const moment = userGroup.moments[currentMomentIndex];
        if (!moment) return;

        isEditingCaption = true;
        pauseMoment('caption');

        const ownerControls = document.getElementById('mvOwnerControls');
        const captionEditor = document.getElementById('mvCaptionEditor');
        const captionInput = document.getElementById('mvCaptionInput');

        if (ownerControls) ownerControls.classList.add('hidden');
        if (captionEditor) captionEditor.classList.remove('hidden');
        if (captionInput) {
            captionInput.value = moment.caption || '';
            captionInput.focus();
            captionInput.select();
        }
    }

    function cancelCaptionEditor(resumePlay = true) {
        isEditingCaption = false;
        const ownerControls = document.getElementById('mvOwnerControls');
        const captionEditor = document.getElementById('mvCaptionEditor');
        if (captionEditor) captionEditor.classList.add('hidden');
        if (ownerControls) ownerControls.classList.remove('hidden');

        if (resumePlay && currentUserId) {
            resumeMoment('caption');
        }
    }

    async function saveCaption() {
        const userGroup = momentsData.find(g => g.user_id === currentUserId || String(g.user_id) === String(currentUserId));
        if (!userGroup) return;
        const moment = userGroup.moments[currentMomentIndex];
        if (!moment) return;

        const input = document.getElementById('mvCaptionInput');
        const newCaption = (input ? input.value : '').trim();

        try {
            const formData = new FormData();
            formData.append('caption', newCaption);

            const res = await fetch(`/messaging/api/moments/${moment.id}/caption/`, {
                method: 'POST',
                headers: {
                    'X-CSRFToken': window.SDH_DATA.csrfToken
                },
                body: formData
            });
            const data = await res.json();
            if (res.ok && data.status === 'ok') {
                moment.caption = data.caption !== undefined ? data.caption : newCaption;
                
                const captionEl = document.getElementById('mvCaption');
                if (captionEl) {
                    if (window.SDH?.Mentions?.format) {
                        captionEl.innerHTML = window.SDH.Mentions.format(moment.caption || '');
                    } else {
                        captionEl.innerText = moment.caption || '';
                    }
                }
                const editBtnText = document.getElementById('mvEditCaptionBtnText');
                if (editBtnText) {
                    editBtnText.innerText = moment.caption ? 'Edit Caption' : 'Add Caption';
                }

                // Show toast confirmation
                const floater = document.createElement('div');
                floater.innerText = "Caption Updated ✓";
                floater.className = 'fixed top-20 left-1/2 -translate-x-1/2 bg-amber-400 text-black font-bold px-4 py-2 rounded-full shadow-2xl animate-float-up z-[100]';
                document.body.appendChild(floater);
                setTimeout(() => floater.remove(), 2000);

                cancelCaptionEditor(true);
            } else {
                alert(data.error || 'Failed to update caption');
            }
        } catch (e) {
            console.error('Failed to update caption:', e);
            alert('Failed to update caption. Please try again.');
        }
    }

    function handleUpdateMomentCaptionEvent(userId, momentId, newCaption) {
        const userGroup = momentsData.find(g => g.user_id === userId || String(g.user_id) === String(userId));
        if (userGroup) {
            const moment = userGroup.moments.find(m => m.id === momentId || String(m.id) === String(momentId));
            if (moment) {
                moment.caption = newCaption;
                if (String(currentUserId) === String(userId)) {
                    const currentMoment = userGroup.moments[currentMomentIndex];
                    if (currentMoment && (currentMoment.id === momentId || String(currentMoment.id) === String(momentId))) {
                        const captionEl = document.getElementById('mvCaption');
                        if (captionEl) {
                            if (window.SDH?.Mentions?.format) {
                                captionEl.innerHTML = window.SDH.Mentions.format(newCaption || '');
                            } else {
                                captionEl.innerText = newCaption || '';
                            }
                        }
                        const editBtnText = document.getElementById('mvEditCaptionBtnText');
                        if (editBtnText) {
                            editBtnText.innerText = newCaption ? 'Edit Caption' : 'Add Caption';
                        }
                    }
                }
            }
        }
    }

    return {
        init,
        retryCurrentMedia,
        showUploadModal,
        toggleUploadFields,
        uploadMoment,
        cancelActiveUpload,
        dismissFloatingUpload,
        retryLastUpload,
        reopenUploadFromError,
        openViewer,
        closeViewer,
        nextMoment,
        prevMoment,
        manualPlayVideo,
        toggleVideoMute,
        deleteCurrentMoment,
        sendReaction,
        sendReply,
        setSoundtrackMode,
        searchSpotify,
        clearSpotifySelection,
        updateSoundtrackFile,
        clearSoundtrackFile,
        showSoundtrackUnavailable,
        handleNewMomentEvent,     // Exposed for chat.js WS event routing
        handleDeleteMomentEvent,  // Exposed for chat.js WS event routing
        handleMomentStorageDeletedEvent,
        handleMomentViewedEvent,  // Exposed for chat.js WS event routing
        handleMomentReactedEvent, // Exposed for chat.js WS event routing
        handleUpdateMomentCaptionEvent, // Exposed for chat.js WS event routing
        openCaptionEditor,
        cancelCaptionEditor,
        saveCaption,
        showViews,
        hideViews,
        // Status Privacy APIs
        openPrivacyModal,
        handlePrivacyRadioChange,
        togglePrivacyContact,
        selectAllPrivacyContacts,
        filterPrivacyContacts,
        savePrivacySettings,
        handleMediaSelection,
        clearMediaSelection,
        updateUploadPrivacyBadge,
        getPrivacySettings: () => privacySettings,
        getSvgAvatar
    };

    // ─── STATUS PRIVACY LOGIC ───────────────────────────────────────────────

    async function loadPrivacySettings() {
        try {
            const res = await fetch('/messaging/api/moments/privacy/');
            if (!res.ok) return;
            const data = await res.json();
            if (data.status === 'ok') {
                privacySettings.privacy_type = data.privacy_type || 'all';
                privacySettings.custom_user_ids = data.custom_user_ids || [];
                privacySettings.friends = data.friends || [];
                updateUploadPrivacyBadge();
            }
        } catch (e) {
            console.error("Failed to load moment privacy settings", e);
        }
    }

    function updateUploadPrivacyBadge() {
        const type = uploadPrivacyType || privacySettings.privacy_type;
        const customIds = uploadCustomUserIds !== null ? uploadCustomUserIds : privacySettings.custom_user_ids;

        const iconEl = document.getElementById('muPrivacyIcon');
        const labelEl = document.getElementById('muPrivacyLabel');
        if (!iconEl || !labelEl) return;

        if (type === 'all') {
            iconEl.textContent = '👥';
            labelEl.textContent = 'All Contacts';
        } else if (type === 'exclude') {
            iconEl.textContent = '🚫';
            const count = customIds ? customIds.length : 0;
            labelEl.textContent = count === 0 ? 'All Contacts' : `${count} excluded`;
        } else if (type === 'only') {
            iconEl.textContent = '⭐';
            const count = customIds ? customIds.length : 0;
            labelEl.textContent = count === 0 ? 'No contacts selected' : `${count} selected`;
        }
    }

    function purgeSearchAutofill() {
        const inp = document.getElementById('mpSearchInput');
        if (!inp) return;
        const curUser = (window.SDH_DATA?.currentUser || '').toLowerCase();
        const check = () => {
            if (inp.value && (inp.value.toLowerCase() === curUser || inp.value.toLowerCase() === 'raj_123')) {
                inp.value = '';
                renderContactsList('');
            }
        };
        inp.value = '';
        requestAnimationFrame(check);
        setTimeout(check, 50);
        setTimeout(check, 150);
        setTimeout(check, 350);
    }

    async function openPrivacyModal(fromUpload = false) {
        isFromUploadModal = fromUpload;
        const modal = document.getElementById('momentPrivacyModal');
        if (!modal) return;

        if (!privacySettings.friends || privacySettings.friends.length === 0) {
            await loadPrivacySettings();
        }

        tempPrivacyType = (fromUpload && uploadPrivacyType) ? uploadPrivacyType : privacySettings.privacy_type;
        const sourceIds = (fromUpload && uploadCustomUserIds !== null) ? uploadCustomUserIds : privacySettings.custom_user_ids;
        tempSelectedUserIds = new Set(sourceIds);

        const radios = document.querySelectorAll('input[name="moment_privacy"]');
        radios.forEach(r => {
            r.checked = (r.value === tempPrivacyType);
        });

        const searchInp = document.getElementById('mpSearchInput');
        if (searchInp) {
            searchInp.value = '';
            if (!searchInp.dataset.boundPurge) {
                searchInp.dataset.boundPurge = 'true';
                searchInp.addEventListener('focus', () => purgeSearchAutofill());
                searchInp.addEventListener('input', () => {
                    const curUser = (window.SDH_DATA?.currentUser || '').toLowerCase();
                    if (searchInp.value && (searchInp.value.toLowerCase() === curUser || searchInp.value.toLowerCase() === 'raj_123')) {
                        searchInp.value = '';
                        renderContactsList('');
                    }
                });
                searchInp.addEventListener('animationstart', (e) => {
                    if (e.animationName && e.animationName.includes('onautofill')) {
                        purgeSearchAutofill();
                    }
                });
            }
        }
        purgeSearchAutofill();

        renderPrivacyContactsUI();
        modal.classList.remove('hidden');
    }

    function handlePrivacyRadioChange(newType) {
        tempPrivacyType = newType;
        const searchInp = document.getElementById('mpSearchInput');
        if (searchInp) searchInp.value = '';
        purgeSearchAutofill();
        renderPrivacyContactsUI();
    }

    function renderPrivacyContactsUI() {
        const contactsSection = document.getElementById('mpContactsSection');
        const headingEl = document.getElementById('mpSelectionHeading');
        const excludedBadge = document.getElementById('mpExcludedBadge');
        const includedBadge = document.getElementById('mpIncludedBadge');

        const count = tempSelectedUserIds.size;
        if (tempPrivacyType === 'exclude') {
            excludedBadge?.classList.remove('hidden');
            if (excludedBadge) excludedBadge.textContent = `${count} excluded`;
            includedBadge?.classList.add('hidden');
        } else if (tempPrivacyType === 'only') {
            includedBadge?.classList.remove('hidden');
            if (includedBadge) includedBadge.textContent = `${count} selected`;
            excludedBadge?.classList.add('hidden');
        } else {
            excludedBadge?.classList.add('hidden');
            includedBadge?.classList.add('hidden');
        }

        if (tempPrivacyType === 'all') {
            contactsSection?.classList.add('hidden');
            return;
        }

        contactsSection?.classList.remove('hidden');
        if (headingEl) {
            headingEl.textContent = tempPrivacyType === 'exclude' 
                ? 'Choose contacts to exclude' 
                : 'Choose contacts to share with';
        }

        renderContactsList(document.getElementById('mpSearchInput')?.value || '');
    }

    function renderContactsList(filterText = '') {
        const listEl = document.getElementById('mpContactsList');
        if (!listEl) return;

        const q = filterText.toLowerCase().trim();
        const filtered = (privacySettings.friends || []).filter(f => 
            f.username.toLowerCase().includes(q) || f.full_name.toLowerCase().includes(q)
        );

        if (filtered.length === 0) {
            listEl.innerHTML = `<div class="text-center py-6 text-xs text-divine-muted">No contacts found.</div>`;
            return;
        }

        let html = '';
        filtered.forEach(f => {
            const isChecked = tempSelectedUserIds.has(f.id);
            html += `
                <div class="mp-contact-item flex items-center justify-between p-2.5 rounded-xl hover:bg-white/5 cursor-pointer transition-colors"
                     onclick="SDH.Moments.togglePrivacyContact(${f.id})">
                    <div class="flex items-center gap-3 min-w-0">
                        <img src="${f.avatar}" class="w-9 h-9 rounded-full object-cover border border-white/10 flex-shrink-0" />
                        <div class="min-w-0">
                            <div class="mp-contact-name text-xs font-semibold text-divine-text truncate">${f.full_name}</div>
                            <div class="mp-contact-username text-[10px] text-divine-muted truncate">@${f.username}</div>
                        </div>
                    </div>
                    <input type="checkbox" ${isChecked ? 'checked' : ''} class="w-4 h-4 rounded text-divine-gold focus:ring-divine-gold border-divine-border pointer-events-none" />
                </div>
            `;
        });
        listEl.innerHTML = html;
    }

    function togglePrivacyContact(userId) {
        if (tempSelectedUserIds.has(userId)) {
            tempSelectedUserIds.delete(userId);
        } else {
            tempSelectedUserIds.add(userId);
        }
        renderPrivacyContactsUI();
    }

    function selectAllPrivacyContacts(select) {
        if (select) {
            (privacySettings.friends || []).forEach(f => tempSelectedUserIds.add(f.id));
        } else {
            tempSelectedUserIds.clear();
        }
        renderPrivacyContactsUI();
    }

    function filterPrivacyContacts(val) {
        renderContactsList(val);
    }

    async function savePrivacySettings() {
        const btn = document.getElementById('mpSaveBtn');
        if (btn) {
            btn.disabled = true;
            btn.innerText = 'Saving...';
        }

        const selectedIds = Array.from(tempSelectedUserIds);

        try {
            const res = await fetch('/messaging/api/moments/privacy/', {
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'X-CSRFToken': window.SDH_DATA.csrfToken
                },
                body: JSON.stringify({
                    privacy_type: tempPrivacyType,
                    user_ids: selectedIds
                })
            });
            const data = await res.json();
            if (data.status === 'ok') {
                privacySettings.privacy_type = data.privacy_type;
                privacySettings.custom_user_ids = data.custom_user_ids;
                uploadPrivacyType = data.privacy_type;
                uploadCustomUserIds = data.custom_user_ids;

                updateUploadPrivacyBadge();
                document.getElementById('momentPrivacyModal')?.classList.add('hidden');
                SDH.Chat?.showToast?.('Moment visibility updated successfully.', 'success');
            } else {
                alert(data.error || 'Failed to update visibility settings');
            }
        } catch (e) {
            console.error(e);
            alert('Failed to update visibility settings');
        } finally {
            if (btn) {
                btn.disabled = false;
                btn.innerText = 'Save Preferences';
            }
        }
    }
})();

if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => {
        SDH.Moments.init();
    });
} else {
    SDH.Moments.init();
}

// Extra animation CSS for float-up
const style = document.createElement('style');
style.textContent = `
@keyframes floatUp {
    0% { transform: translate(-50%, 0) scale(0.5); opacity: 0; }
    20% { transform: translate(-50%, -20px) scale(1.2); opacity: 1; }
    100% { transform: translate(-50%, -100px) scale(1); opacity: 0; }
}
.animate-float-up {
    animation: floatUp 1.5s ease-out forwards;
}
@keyframes toastSlide {
    0% { transform: translate(-50%, 20px); opacity: 0; }
    10% { transform: translate(-50%, 0); opacity: 1; }
    85% { transform: translate(-50%, 0); opacity: 1; }
    100% { transform: translate(-50%, 20px); opacity: 0; }
}
.animate-toast {
    animation: toastSlide 3s ease-in-out forwards;
}
`;
document.head.appendChild(style);
