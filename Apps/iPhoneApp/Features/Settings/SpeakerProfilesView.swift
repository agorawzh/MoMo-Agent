import AVFoundation
import Observation
import SwiftUI
import UniformTypeIdentifiers
import MoMoAgentClient
import MoMoArchive
import MoMoAudioDSP

private final class SampleClipPlayerDelegate: NSObject, AVAudioPlayerDelegate, @unchecked Sendable {
    var onFinish: (@Sendable () -> Void)?
    func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        onFinish?()
    }
}

private final class NotificationTokenBag: @unchecked Sendable {
    private let lock = NSLock()
    private var tokens: [NSObjectProtocol] = []

    func add(_ token: NSObjectProtocol) {
        lock.withLock { tokens.append(token) }
    }

    deinit {
        let copy = lock.withLock {
            let existing = tokens
            tokens.removeAll()
            return existing
        }
        for token in copy {
            NotificationCenter.default.removeObserver(token)
        }
    }
}

/// Manages single-slot voiceprint preview playback with monotonic request fencing,
/// UUID-leased earphone capture coordination, and automatic cleanup on app backgrounding
/// or iOS audio-session interruptions/route loss/media-service resets.
@MainActor @Observable
final class VoiceprintSamplePlaybackCoordinator {
    private(set) var loadingID: String?
    private(set) var playingID: String?

    @ObservationIgnored private var playAttempt: UInt64 = 0
    @ObservationIgnored private var activeTask: Task<Void, Never>?
    @ObservationIgnored private var activeLeaseID: UUID?
    @ObservationIgnored private var player: AVAudioPlayer?
    @ObservationIgnored private let delegate = SampleClipPlayerDelegate()
    @ObservationIgnored private let notificationTokens = NotificationTokenBag()

    private nonisolated static let audioSessionQueue = DispatchQueue(
        label: "MoMoAgent.voiceprint-preview-audio-session",
        qos: .userInitiated
    )

    @ObservationIgnored var onBeforeActivate: (() async -> Void)?
    @ObservationIgnored var acquireLease: (() async -> UUID?)?
    @ObservationIgnored var releaseLease: ((UUID) -> Void)?
    @ObservationIgnored private let activateSession: () async throws -> Void
    @ObservationIgnored private let deactivateSession: () -> Void
    @ObservationIgnored private let makePlayer: (Data) async throws -> AVAudioPlayer
    @ObservationIgnored private let startPlayer: (AVAudioPlayer) -> Bool

    init(
        onBeforeActivate: (() async -> Void)? = nil,
        acquireLease: (() async -> UUID?)? = nil,
        releaseLease: ((UUID) -> Void)? = nil,
        activateSession: @escaping () async throws -> Void = {
            try await withCheckedThrowingContinuation { continuation in
                VoiceprintSamplePlaybackCoordinator.audioSessionQueue.async {
                    do {
                        let session = AVAudioSession.sharedInstance()
                        try session.setCategory(.playback, mode: .spokenAudio, options: [.duckOthers])
                        try session.setActive(true)
                        continuation.resume()
                    } catch {
                        continuation.resume(throwing: error)
                    }
                }
            }
        },
        deactivateSession: @escaping () -> Void = {
            VoiceprintSamplePlaybackCoordinator.audioSessionQueue.async {
                let session = AVAudioSession.sharedInstance()
                guard session.category == .playback else { return }
                try? session.setActive(false, options: .notifyOthersOnDeactivation)
            }
        },
        makePlayer: @escaping (Data) async throws -> AVAudioPlayer = {
            try await EnhancedPlaybackAudioRenderer.makeEnhancedAudioPlayer(fromRawData: $0)
        },
        startPlayer: @escaping (AVAudioPlayer) -> Bool = { $0.play() }
    ) {
        self.onBeforeActivate = onBeforeActivate
        self.acquireLease = acquireLease
        self.releaseLease = releaseLease
        self.activateSession = activateSession
        self.deactivateSession = deactivateSession
        self.makePlayer = makePlayer
        self.startPlayer = startPlayer
        installAudioSessionObservers()
    }

    func toggle(
        id: String,
        fetchAudio: @escaping () async throws -> Data,
        onFailure: @escaping (String) -> Void
    ) {
        // Clicking the currently playing or currently loading item cancels and releases its lease immediately.
        if playingID == id || loadingID == id {
            stop()
            return
        }
        stop()
        playAttempt &+= 1
        let attempt = playAttempt
        loadingID = id
        activeTask = Task { @MainActor [weak self] in
            guard let self else { return }
            defer {
                if self.playAttempt == attempt {
                    self.loadingID = nil
                    self.activeTask = nil
                }
            }
            var acquiredLease: UUID?
            var activatedAudioSession = false
            do {
                let data = try await fetchAudio()
                guard self.playAttempt == attempt, !Task.isCancelled else { return }
                let builtPlayer = try await self.makePlayer(data)
                guard self.playAttempt == attempt, !Task.isCancelled else { return }

                // Acquire the voiceprint lease BEFORE stopping main playback so earphone.audioSessionLeases
                // transitions smoothly {playback} -> {playback, vp} -> {vp} without dropping to 0 and churning HFP.
                let lease = await self.acquireLease?()
                guard self.playAttempt == attempt, !Task.isCancelled else {
                    if let lease { self.releaseLease?(lease) }
                    return
                }
                acquiredLease = lease
                self.activeLeaseID = lease

                await self.onBeforeActivate?()
                guard self.playAttempt == attempt, !Task.isCancelled else {
                    self.releaseOwnedResources(lease: acquiredLease, deactivateAudio: false)
                    return
                }

                try await self.activateSession()
                activatedAudioSession = true
                guard self.playAttempt == attempt, !Task.isCancelled else {
                    self.releaseOwnedResources(lease: acquiredLease, deactivateAudio: true)
                    return
                }

                self.delegate.onFinish = { [weak self] in
                    Task { @MainActor [weak self] in
                        guard let self, self.playAttempt == attempt else { return }
                        self.stop()
                    }
                }
                builtPlayer.delegate = self.delegate
                guard self.startPlayer(builtPlayer) else {
                    self.releaseOwnedResources(lease: acquiredLease, deactivateAudio: true)
                    onFailure("无法播放音频。")
                    return
                }
                self.player = builtPlayer
                self.playingID = id
                self.loadingID = nil
            } catch is CancellationError {
                self.releaseOwnedResources(lease: acquiredLease, deactivateAudio: activatedAudioSession)
            } catch {
                self.releaseOwnedResources(lease: acquiredLease, deactivateAudio: activatedAudioSession)
                if self.playAttempt == attempt {
                    onFailure(error.localizedDescription)
                }
            }
        }
    }

    func handleScenePhaseChange(_ phase: ScenePhase) {
        if phase != .active {
            stop()
        }
    }

    func stop() {
        playAttempt &+= 1
        activeTask?.cancel()
        activeTask = nil
        loadingID = nil
        let hadPlayer = (playingID != nil || player != nil)
        playingID = nil
        player?.delegate = nil
        player?.stop()
        player = nil
        if hadPlayer {
            deactivateSession()
        }
        if let lease = activeLeaseID {
            activeLeaseID = nil
            releaseLease?(lease)
        }
    }

    private func releaseOwnedResources(lease: UUID?, deactivateAudio: Bool) {
        if deactivateAudio {
            deactivateSession()
        }
        if let lease, activeLeaseID == lease {
            activeLeaseID = nil
            releaseLease?(lease)
        }
    }

    private func installAudioSessionObservers() {
        let center = NotificationCenter.default
        notificationTokens.add(
            center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: nil) { [weak self] note in
                guard let raw = note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt,
                      AVAudioSession.InterruptionType(rawValue: raw) == .began else { return }
                Task { @MainActor [weak self] in self?.stop() }
            }
        )
        notificationTokens.add(
            center.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: nil) { [weak self] note in
                guard let raw = note.userInfo?[AVAudioSessionRouteChangeReasonKey] as? UInt,
                      AVAudioSession.RouteChangeReason(rawValue: raw) == .oldDeviceUnavailable else { return }
                Task { @MainActor [weak self] in self?.stop() }
            }
        )
        notificationTokens.add(
            center.addObserver(forName: AVAudioSession.mediaServicesWereResetNotification, object: nil, queue: nil) { [weak self] _ in
                Task { @MainActor [weak self] in self?.stop() }
            }
        )
    }
}

/// Clean AI-native People & Voiceprints screen on iPhone.
struct SpeakerProfilesView: View {
    let archive: ArchiveStore
    var remoteAgent: PhoneRemoteAgent? = nil
    var uploader: AudioUploadCoordinator? = nil
    var onSpeakersChanged: (() async -> Void)? = nil
    var onBeforePreviewPlayback: (() async -> Void)? = nil
    var acquireAudioSessionLease: (() async -> UUID?)? = nil
    var releaseAudioSessionLease: ((UUID) -> Void)? = nil

    @Environment(\.scenePhase) private var scenePhase
    @State private var macProfiles: [VoiceprintProfile] = []
    @State private var unclaimedGuests: [VoiceprintUnclaimedGuest] = []
    @State private var localPeople: [SpeakerProfile] = []
    @State private var loaded = false
    @State private var rematching = false
    @State private var rematchMessage: String?
    @State private var failure: String?

    @State private var showingOnboarding = false
    @State private var showingNewPerson = false
    @State private var showUnclaimedGuests = false
    @State private var selectedProfile: VoiceprintProfile?
    @State private var claimingGuest: VoiceprintUnclaimedGuest?
    @State private var deletingMacProfile: VoiceprintProfile?

    @State private var listPreview = VoiceprintSamplePlaybackCoordinator()

    private var isConnectedToMac: Bool { remoteAgent?.backendDataClient != nil }
    private var ownerProfile: VoiceprintProfile? { macProfiles.first(where: \.isOwner) }
    private var sortedProfiles: [VoiceprintProfile] {
        macProfiles.sorted { ($0.isOwner ? 0 : 1) < ($1.isOwner ? 0 : 1) }
    }

    var body: some View {
        List {
            if isConnectedToMac {
                macRosterContent
            } else {
                offlineContent
            }
        }
        .overlay {
            if !loaded && failure == nil { ProgressView() }
        }
        .buttonStyle(.automatic)
        .phoneSoftTopEdge()
        .navigationTitle("人物声纹")
        .navigationBarTitleDisplayMode(.inline)
        .tint(MoMoPalette.ink)
        .toolbar {
            if isConnectedToMac {
                ToolbarItemGroup(placement: .topBarTrailing) {
                    Menu {
                        Button {
                            listPreview.stop()
                            showingOnboarding = true
                        } label: {
                            Label("录下我的声音", systemImage: "mic")
                        }
                        .accessibilityIdentifier("speaker.owner.onboarding")

                        if !macProfiles.isEmpty {
                            Button {
                                Task { await runGlobalRematch() }
                            } label: {
                                Label("重新匹配历史录音", systemImage: "waveform.badge.magnifyingglass")
                            }
                            .disabled(rematching)
                            .accessibilityIdentifier("speaker.rematch.all")
                        }
                    } label: {
                        Image(systemName: "ellipsis")
                    }
                    .accessibilityLabel("更多")
                    .accessibilityIdentifier("speaker.more.menu")

                    Button {
                        listPreview.stop()
                        showingNewPerson = true
                    } label: {
                        Image(systemName: "plus")
                    }
                    .accessibilityLabel("添加人物")
                    .accessibilityIdentifier("speaker.add.person")
                }
            }
        }
        .task {
            configurePreviewCoordinator()
            await reload()
        }
        .refreshable { await reload() }
        .onChange(of: scenePhase) { _, phase in
            listPreview.handleScenePhaseChange(phase)
        }
        .onDisappear { listPreview.stop() }
        .sheet(isPresented: $showingOnboarding) {
            if let remoteAgent {
                NavigationStack {
                    VoiceprintOnboardingView(
                        remoteAgent: remoteAgent,
                        onFinish: {
                            showingOnboarding = false
                            Task {
                                await reload()
                                await uploader?.syncRemoteTranscriptsFromMac(force: true)
                                await onSpeakersChanged?()
                            }
                        },
                        onSkip: nil
                    )
                    .toolbar {
                        ToolbarItem(placement: .cancellationAction) {
                            Button("关闭") { showingOnboarding = false }
                        }
                    }
                }
            }
        }
        .sheet(isPresented: $showingNewPerson) {
            if let client = remoteAgent?.backendDataClient {
                MacNewVoiceprintPersonSheet(client: client) { created in
                    showingNewPerson = false
                    Task {
                        await reload()
                        selectedProfile = created
                    }
                }
            }
        }
        .sheet(item: $selectedProfile) { profile in
            if let remoteAgent, let client = remoteAgent.backendDataClient {
                MacVoiceprintPersonDetailSheet(
                    remoteAgent: remoteAgent,
                    client: client,
                    profile: profile,
                    onBeforePreviewPlayback: onBeforePreviewPlayback,
                    acquireAudioSessionLease: acquireAudioSessionLease,
                    releaseAudioSessionLease: releaseAudioSessionLease,
                    onChanged: {
                        await reload()
                        await uploader?.syncRemoteTranscriptsFromMac(force: true)
                        await onSpeakersChanged?()
                    }
                )
            }
        }
        .sheet(item: $claimingGuest) { guest in
            if let client = remoteAgent?.backendDataClient {
                MacClaimGuestSheet(
                    client: client,
                    guest: guest,
                    profiles: sortedProfiles,
                    onClaimed: { message in
                        claimingGuest = nil
                        rematchMessage = message
                        Task {
                            await reload()
                            await uploader?.syncRemoteTranscriptsFromMac(force: true)
                            await onSpeakersChanged?()
                        }
                    }
                )
            }
        }
        .confirmationDialog(
            "删除人物？",
            isPresented: Binding(get: { deletingMacProfile != nil }, set: { if !$0 { deletingMacProfile = nil } }),
            titleVisibility: .visible,
            presenting: deletingMacProfile
        ) { person in
            Button("删除 \(person.name)", role: .destructive) {
                Task { await deleteMacProfile(person) }
            }
        } message: { _ in
            Text("保留原始录音与文字。")
        }
        .alert("操作失败", isPresented: Binding(get: { failure != nil }, set: { if !$0 { failure = nil } })) {
            Button("好", role: .cancel) { failure = nil }
        } message: { Text(failure ?? "") }
    }

    @ViewBuilder
    private var macRosterContent: some View {
        if ownerProfile == nil || (ownerProfile?.sampleCount ?? 0) == 0 {
            Section {
                Button {
                    listPreview.stop()
                    showingOnboarding = true
                } label: {
                    HStack(spacing: 12) {
                        Circle()
                            .fill(MoMoPalette.successBackground)
                            .frame(width: 34, height: 34)
                            .overlay {
                                Image(systemName: "waveform")
                                    .font(.callout.weight(.semibold))
                                    .foregroundStyle(MoMoPalette.success)
                            }
                        Text("录下我的声音")
                            .fontWeight(.medium)
                            .foregroundStyle(MoMoPalette.ink)
                        Spacer()
                        Image(systemName: "chevron.right")
                            .font(.caption.weight(.semibold))
                            .foregroundStyle(.tertiary)
                    }
                }
                .accessibilityIdentifier("speaker.owner.onboarding")
            }
        }

        Section {
            if sortedProfiles.isEmpty && loaded {
                Text("暂无人物")
                    .foregroundStyle(MoMoPalette.muted)
            } else {
                ForEach(sortedProfiles) { person in
                    rosterRow(person)
                        .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                            Button(role: .destructive) {
                                deletingMacProfile = person
                            } label: {
                                Label("删除", systemImage: "trash")
                            }
                        }
                }
            }
        } footer: {
            if rematching {
                HStack(spacing: 8) {
                    ProgressView().controlSize(.small)
                    Text("正在匹配…")
                }
            } else if let rematchMessage {
                Text(rematchMessage)
            }
        }

        if !unclaimedGuests.isEmpty {
            Section {
                DisclosureGroup("未命名的常见声音（\(unclaimedGuests.count)）", isExpanded: $showUnclaimedGuests) {
                    ForEach(unclaimedGuests) { guest in
                        unclaimedGuestRow(guest)
                            .swipeActions(edge: .trailing, allowsFullSwipe: true) {
                                Button(role: .destructive) {
                                    Task { await dismissUnclaimedGuest(guest) }
                                } label: {
                                    Label("忽略", systemImage: "eye.slash")
                                }
                            }
                    }
                }
            }
        }
    }

    private func unclaimedGuestRow(_ guest: VoiceprintUnclaimedGuest) -> some View {
        let playKey = "guest:\(guest.id)"
        let isPlaying = (listPreview.playingID == playKey)
        return HStack(spacing: 12) {
            Circle()
                .fill(MoMoPalette.ink.opacity(0.06))
                .frame(width: 34, height: 34)
                .overlay {
                    Image(systemName: "waveform")
                        .font(.callout.weight(.semibold))
                        .foregroundStyle(MoMoPalette.muted)
                }

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 6) {
                    Text(guest.dayCount >= 2 ? "\(guest.recordingCount) 段录音 · \(guest.dayCount) 天" : "\(guest.recordingCount) 段录音")
                        .foregroundStyle(MoMoPalette.ink)
                    Text(String(format: "%.0fs", max(1, guest.totalCleanSeconds)))
                        .font(.caption.monospacedDigit())
                        .foregroundStyle(.tertiary)
                }
                if !guest.sampleExcerpt.isEmpty {
                    Text("“\(guest.sampleExcerpt)”")
                        .font(.caption)
                        .foregroundStyle(MoMoPalette.muted)
                        .lineLimit(1)
                }
            }

            Spacer(minLength: 6)

            if let clip = guest.previewClip {
                Button {
                    toggleGuestPlay(guestID: guest.id, clip: clip)
                } label: {
                    Group {
                        if listPreview.loadingID == playKey {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: isPlaying ? "stop.circle.fill" : "play.circle.fill")
                                .font(.title3)
                                .foregroundStyle(isPlaying ? MoMoPalette.success : MoMoPalette.muted)
                        }
                    }
                    .frame(width: 32, height: 32)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(isPlaying || listPreview.loadingID == playKey ? "停止试听" : "试听声音")
            }

            Button("认领") {
                listPreview.stop()
                claimingGuest = guest
            }
            .buttonStyle(.bordered)
            .controlSize(.small)
        }
    }

    private func rosterRow(_ person: VoiceprintProfile) -> some View {
        let firstClip = person.samples.first(where: \.hasClip)
        let isPlaying = (listPreview.playingID == person.id)
        return HStack(spacing: 12) {
            Button {
                listPreview.stop()
                selectedProfile = person
            } label: {
                HStack(spacing: 12) {
                    Circle()
                        .fill(person.isOwner ? MoMoPalette.successBackground : MoMoPalette.ink.opacity(0.07))
                        .frame(width: 34, height: 34)
                        .overlay {
                            Text(String(person.name.prefix(1)))
                                .font(.callout.weight(.semibold))
                                .foregroundStyle(person.isOwner ? MoMoPalette.success : MoMoPalette.ink)
                        }
                    HStack(spacing: 6) {
                        Text(person.name)
                            .foregroundStyle(MoMoPalette.ink)
                        if person.isOwner {
                            Text("本人")
                                .font(.caption2.weight(.medium))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1.5)
                                .background(MoMoPalette.successBackground, in: Capsule())
                                .foregroundStyle(MoMoPalette.success)
                        } else if person.autoClaimed {
                            Text("自动")
                                .font(.caption2.weight(.medium))
                                .padding(.horizontal, 6)
                                .padding(.vertical, 1.5)
                                .background(MoMoPalette.ink.opacity(0.06), in: Capsule())
                                .foregroundStyle(MoMoPalette.muted)
                        }
                    }
                    Spacer(minLength: 8)
                    if person.sampleCount > 0 {
                        Text(String(format: "%.0fs", max(1, person.totalCleanSeconds)))
                            .font(.caption.monospacedDigit())
                            .foregroundStyle(.tertiary)
                    } else {
                        Text("未录")
                            .font(.caption)
                            .foregroundStyle(.tertiary)
                    }
                }
                .contentShape(Rectangle())
            }
            .buttonStyle(.plain)

            if let sample = firstClip {
                Button {
                    toggleListPlay(profile: person, sample: sample)
                } label: {
                    Group {
                        if listPreview.loadingID == person.id {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: isPlaying ? "stop.circle.fill" : "play.circle.fill")
                                .font(.title3)
                                .foregroundStyle(isPlaying ? MoMoPalette.success : MoMoPalette.muted)
                        }
                    }
                    .frame(width: 32, height: 32)
                    .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(isPlaying || listPreview.loadingID == person.id ? "停止试听" : "试听\(person.name)")
                .accessibilityIdentifier("speaker.row.play.\(person.id)")
            }

            Image(systemName: "chevron.right")
                .font(.caption.weight(.semibold))
                .foregroundStyle(.tertiary)
        }
    }

    @ViewBuilder
    private var offlineContent: some View {
        Section {
            Label("连接 Mac 后可管理声纹", systemImage: "desktopcomputer")
                .foregroundStyle(MoMoPalette.muted)
        }
        if !localPeople.isEmpty {
            Section {
                ForEach(localPeople) { person in
                    Text(person.name)
                }
            }
        }
    }

    private func configurePreviewCoordinator() {
        listPreview.onBeforeActivate = onBeforePreviewPlayback
        listPreview.acquireLease = acquireAudioSessionLease
        listPreview.releaseLease = releaseAudioSessionLease
    }

    private func toggleListPlay(profile: VoiceprintProfile, sample: VoiceprintSample) {
        guard let client = remoteAgent?.backendDataClient else { return }
        configurePreviewCoordinator()
        listPreview.toggle(
            id: profile.id,
            fetchAudio: {
                try await client.fetchVoiceprintSampleAudio(profileID: profile.id, sampleID: sample.id)
            },
            onFailure: { message in
                failure = message
            }
        )
    }

    private func toggleGuestPlay(guestID: String, clip: VoiceprintGuestPreviewClip) {
        guard let client = remoteAgent?.backendDataClient else { return }
        configurePreviewCoordinator()
        listPreview.toggle(
            id: "guest:\(guestID)",
            fetchAudio: {
                try await client.fetchAudioClip(
                    chunkIDString: clip.chunkId,
                    startMicroseconds: clip.startUs,
                    endMicroseconds: clip.endUs
                )
            },
            onFailure: { message in
                failure = message
            }
        )
    }

    private func dismissUnclaimedGuest(_ guest: VoiceprintUnclaimedGuest) async {
        guard let client = remoteAgent?.backendDataClient else { return }
        listPreview.stop()
        do {
            _ = try await client.dismissUnclaimedGuest(clusters: guest.clusters)
            unclaimedGuests.removeAll { $0.id == guest.id }
        } catch {
            failure = error.localizedDescription
        }
    }

    private func reload() async {
        if let client = remoteAgent?.backendDataClient {
            do {
                let roster = try await client.voiceprintRoster(includeGuests: true)
                macProfiles = roster.profiles
                unclaimedGuests = roster.unclaimedGuests ?? []
                loaded = true
                return
            } catch {
                failure = error.localizedDescription
            }
        }
        do {
            localPeople = try await archive.speakerProfiles()
            loaded = true
        } catch {
            failure = error.localizedDescription
            loaded = true
        }
    }

    private func deleteMacProfile(_ profile: VoiceprintProfile) async {
        guard let client = remoteAgent?.backendDataClient else { return }
        listPreview.stop()
        do {
            try await client.deleteVoiceprintProfile(id: profile.id)
            await reload()
            await uploader?.syncRemoteTranscriptsFromMac(force: true)
            await onSpeakersChanged?()
        } catch {
            failure = error.localizedDescription
        }
    }

    private func runGlobalRematch() async {
        guard let client = remoteAgent?.backendDataClient else { return }
        rematching = true
        rematchMessage = nil
        defer { rematching = false }
        do {
            let summary = try await client.rematchVoiceprints()
            rematchMessage = String(format: "已匹配 %d 处（%.1f ms）", summary.updatedSpans, summary.elapsedMs)
            await uploader?.syncRemoteTranscriptsFromMac(force: true)
            await onSpeakersChanged?()
        } catch {
            failure = error.localizedDescription
        }
    }
}

private struct MacNewVoiceprintPersonSheet: View {
    let client: AgentClient
    let onCreated: (VoiceprintProfile) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var aliasesText = ""
    @State private var saving = false
    @State private var error: String?
    @FocusState private var nameFocused: Bool

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    TextField("姓名", text: $name)
                        .textContentType(.name)
                        .focused($nameFocused)
                        .submitLabel(.done)
                        .onSubmit { Task { await create() } }
                    TextField("别名（可选，逗号分隔）", text: $aliasesText)
                }
                if let error {
                    Section {
                        Text(error).font(.footnote).foregroundStyle(MoMoPalette.failure)
                    }
                }
            }
            .navigationTitle("添加人物")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }.disabled(saving)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("添加") { Task { await create() } }
                        .disabled(saving || name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
            }
            .onAppear { nameFocused = true }
        }
        .presentationDetents([.height(260), .medium])
    }

    private func create() async {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, !saving else { return }
        saving = true; error = nil
        defer { saving = false }
        let aliases = aliasesText
            .split(whereSeparator: { $0 == "," || $0 == "，" || $0 == "、" })
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        do {
            let profile = try await client.createVoiceprintProfile(name: trimmed, isOwner: false, aliases: aliases)
            onCreated(profile)
        } catch {
            self.error = error.localizedDescription
        }
    }
}

private struct MacVoiceprintPersonDetailSheet: View {
    let remoteAgent: PhoneRemoteAgent
    let client: AgentClient
    @State var profile: VoiceprintProfile
    var onBeforePreviewPlayback: (() async -> Void)? = nil
    var acquireAudioSessionLease: (() async -> UUID?)? = nil
    var releaseAudioSessionLease: ((UUID) -> Void)? = nil
    let onChanged: () async -> Void

    @Environment(\.dismiss) private var dismiss
    @Environment(\.scenePhase) private var scenePhase
    @State private var name: String = ""
    @State private var aliasesText: String = ""
    @State private var notes: String = ""
    @State private var saving = false
    @State private var importingFile = false
    @State private var showingRecorder = false
    @State private var statusBanner: String?
    @State private var error: String?
    @State private var samplePreview = VoiceprintSamplePlaybackCoordinator()

    var body: some View {
        NavigationStack {
            Form {
                Section {
                    LabeledContent("姓名") {
                        TextField("姓名", text: $name)
                            .multilineTextAlignment(.trailing)
                            .submitLabel(.done)
                            .onSubmit { Task { await saveProfileInfoIfDirty() } }
                    }
                    LabeledContent("别名") {
                        TextField("逗号分隔", text: $aliasesText)
                            .multilineTextAlignment(.trailing)
                            .submitLabel(.done)
                            .onSubmit { Task { await saveProfileInfoIfDirty() } }
                    }
                    LabeledContent("备注") {
                        TextField("可选", text: $notes)
                            .multilineTextAlignment(.trailing)
                            .submitLabel(.done)
                            .onSubmit { Task { await saveProfileInfoIfDirty() } }
                    }
                }

                Section("声音") {
                    ForEach(profile.samples) { sample in
                        HStack(spacing: 12) {
                            if sample.hasClip {
                                Button {
                                    toggleSamplePlayback(sample)
                                } label: {
                                    Group {
                                        if samplePreview.loadingID == sample.id {
                                            ProgressView().controlSize(.small)
                                        } else {
                                            Image(systemName: samplePreview.playingID == sample.id ? "stop.circle.fill" : "play.circle.fill")
                                                .font(.title3)
                                                .foregroundStyle(samplePreview.playingID == sample.id ? MoMoPalette.success : MoMoPalette.ink)
                                        }
                                    }
                                    .frame(width: 34, height: 34)
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .accessibilityLabel(samplePreview.playingID == sample.id || samplePreview.loadingID == sample.id ? "停止试听" : "试听")
                                .accessibilityIdentifier("voiceprint.sample.play.\(sample.id)")
                            }
                            Text(String(format: "%.1fs", sample.cleanSeconds))
                                .monospacedDigit()
                            Spacer()
                            Text(friendlySource(sample))
                                .font(.caption)
                                .foregroundStyle(MoMoPalette.muted)
                        }
                        .swipeActions(edge: .trailing) {
                            Button(role: .destructive) {
                                Task { await deleteSample(sample) }
                            } label: {
                                Label("删除", systemImage: "trash")
                            }
                        }
                    }

                    Button {
                        samplePreview.stop()
                        showingRecorder = true
                    } label: {
                        Label("录制一段", systemImage: "mic")
                    }
                    .disabled(saving)

                    Button {
                        importingFile = true
                    } label: {
                        Label("导入音频", systemImage: "square.and.arrow.down")
                    }
                    .disabled(saving)

                    if let statusBanner {
                        Text(statusBanner)
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.success)
                    }
                    if let error {
                        Text(error)
                            .font(.footnote)
                            .foregroundStyle(MoMoPalette.failure)
                    }
                }
            }
            .navigationTitle(profile.name)
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .confirmationAction) {
                    Button("完成") {
                        Task {
                            await saveProfileInfoIfDirty()
                            dismiss()
                        }
                    }
                }
            }
            .onAppear {
                name = profile.name
                aliasesText = profile.aliases.joined(separator: ", ")
                notes = profile.notes
                configureSamplePreviewCoordinator()
            }
            .onChange(of: scenePhase) { _, phase in
                samplePreview.handleScenePhaseChange(phase)
            }
            .onDisappear { samplePreview.stop() }
            .sheet(isPresented: $showingRecorder) {
                NavigationStack {
                    VoiceprintOnboardingView(
                        remoteAgent: remoteAgent,
                        targetProfile: profile,
                        onFinish: {
                            showingRecorder = false
                            Task {
                                if let fresh = try? await client.voiceprintProfiles().first(where: { $0.id == profile.id }) {
                                    profile = fresh
                                }
                                await onChanged()
                            }
                        },
                        onSkip: nil
                    )
                    .toolbar {
                        ToolbarItem(placement: .cancellationAction) {
                            Button("关闭") { showingRecorder = false }
                        }
                    }
                }
            }
            .fileImporter(
                isPresented: $importingFile,
                allowedContentTypes: [.audio, .mpeg4Audio, .wav, .mp3],
                allowsMultipleSelection: false
            ) { result in
                guard case .success(let urls) = result, let url = urls.first else { return }
                Task { await uploadAudioFile(url) }
            }
        }
    }

    private func friendlySource(_ s: VoiceprintSample) -> String {
        if s.sourceKind == "auto_claim" { return "自动认领" }
        if s.sourceKind == "auto_adapt" { return "自动优化" }
        if s.sourceKind == "transcript_bind" || s.sourceKind == "transcript_confirm" { return "录音" }
        if s.sourceDevice.contains("iphone") { return "iPhone" }
        if s.sourceDevice.contains("mac") { return "Mac" }
        return "导入"
    }

    private func saveProfileInfoIfDirty() async {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        let aliases = aliasesText
            .split(whereSeparator: { $0 == "," || $0 == "，" || $0 == "、" })
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
        guard trimmed != profile.name || aliases != profile.aliases || notes != profile.notes else { return }
        saving = true; error = nil
        defer { saving = false }
        do {
            profile = try await client.updateVoiceprintProfile(
                id: profile.id,
                name: trimmed,
                isOwner: profile.isOwner,
                aliases: aliases,
                memoryFile: profile.memoryFile,
                notes: notes
            )
            await onChanged()
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func uploadAudioFile(_ url: URL) async {
        let accessed = url.startAccessingSecurityScopedResource()
        defer { if accessed { url.stopAccessingSecurityScopedResource() } }
        guard let rawData = try? Data(contentsOf: url), !rawData.isEmpty else {
            error = "无法读取音频文件。"
            return
        }
        // Keep voiceprint imports strictly below Relay's 512 KB request limit by transcoding
        // oversized files (>460 KB) into compact 16 kHz mono AAC (up to 60s -> ~180 KB).
        if rawData.count > 460 * 1024 {
            saving = true; error = nil; statusBanner = nil
            do {
                let transcoded = try await AudioUploadCoordinator.transcodeVoiceprintClipToRelaySafeAAC(
                    sourceURL: url,
                    maxDurationSeconds: 60.0
                )
                saving = false
                await enrollBytes(transcoded, filename: "iphone-import.m4a", device: "iphone_import")
            } catch {
                saving = false
                self.error = error.localizedDescription
            }
            return
        }
        await enrollBytes(rawData, filename: url.lastPathComponent, device: "iphone_import")
    }

    private func enrollBytes(_ data: Data, filename: String, device: String) async {
        saving = true; error = nil; statusBanner = nil
        defer { saving = false }
        do {
            let res = try await client.enrollVoiceprintSample(
                profileID: profile.id,
                audioData: data,
                filename: filename,
                sourceDevice: device
            )
            profile = res.profile
            statusBanner = res.rematch.updatedSpans > 0 ? "已记住 · 更新 \(res.rematch.updatedSpans) 处" : "已记住"
            await onChanged()
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func deleteSample(_ sample: VoiceprintSample) async {
        samplePreview.stop()
        saving = true; error = nil
        defer { saving = false }
        do {
            try await client.deleteVoiceprintSample(profileID: profile.id, sampleID: sample.id)
            let updated = try await client.voiceprintProfiles()
            if let fresh = updated.first(where: { $0.id == profile.id }) {
                profile = fresh
            }
            await onChanged()
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func configureSamplePreviewCoordinator() {
        samplePreview.onBeforeActivate = onBeforePreviewPlayback
        samplePreview.acquireLease = acquireAudioSessionLease
        samplePreview.releaseLease = releaseAudioSessionLease
    }

    private func toggleSamplePlayback(_ sample: VoiceprintSample) {
        configureSamplePreviewCoordinator()
        error = nil
        samplePreview.toggle(
            id: sample.id,
            fetchAudio: {
                try await client.fetchVoiceprintSampleAudio(profileID: profile.id, sampleID: sample.id)
            },
            onFailure: { message in
                self.error = message
            }
        )
    }
}

private struct MacClaimGuestSheet: View {
    let client: AgentClient
    let guest: VoiceprintUnclaimedGuest
    let profiles: [VoiceprintProfile]
    let onClaimed: (String) -> Void

    @Environment(\.dismiss) private var dismiss
    @State private var name = ""
    @State private var isOwner = false
    @State private var saving = false
    @State private var error: String?
    @FocusState private var nameFocused: Bool

    private var hasOwner: Bool { profiles.contains(where: \.isOwner) }

    var body: some View {
        NavigationStack {
            Form {
                if !guest.sampleExcerpt.isEmpty {
                    Section {
                        Text("“\(guest.sampleExcerpt)”")
                            .font(.subheadline)
                            .foregroundStyle(MoMoPalette.muted)
                    }
                }

                Section("新建人物") {
                    TextField("姓名", text: $name)
                        .textContentType(.name)
                        .focused($nameFocused)
                        .submitLabel(.done)
                        .onSubmit { Task { await claimAsNew() } }
                    if !hasOwner {
                        Toggle("这是我本人", isOn: $isOwner)
                    }
                }

                if !profiles.isEmpty {
                    Section("或合并到已有的人物") {
                        ForEach(profiles) { profile in
                            Button {
                                Task { await claimInto(profile: profile) }
                            } label: {
                                HStack {
                                    Text(profile.name)
                                        .foregroundStyle(MoMoPalette.ink)
                                    if profile.isOwner {
                                        Text("本人")
                                            .font(.caption2.weight(.medium))
                                            .padding(.horizontal, 6)
                                            .padding(.vertical, 1.5)
                                            .background(MoMoPalette.successBackground, in: Capsule())
                                            .foregroundStyle(MoMoPalette.success)
                                    }
                                    Spacer()
                                    Text("合并")
                                        .font(.caption)
                                        .foregroundStyle(MoMoPalette.muted)
                                }
                            }
                            .disabled(saving)
                        }
                    }
                }

                if let error {
                    Section {
                        Text(error).font(.footnote).foregroundStyle(MoMoPalette.failure)
                    }
                }
            }
            .navigationTitle("认领声音")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("取消") { dismiss() }.disabled(saving)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("认领") { Task { await claimAsNew() } }
                        .disabled(saving || (!isOwner && name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty))
                }
            }
            .onAppear { nameFocused = true }
        }
        .presentationDetents([.medium, .large])
    }

    private func claimAsNew() async {
        let trimmed = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard isOwner || !trimmed.isEmpty, !saving else { return }
        saving = true; error = nil
        defer { saving = false }
        do {
            let res = try await client.claimUnclaimedGuest(
                clusters: guest.clusters,
                targetName: trimmed.isEmpty && isOwner ? "我" : trimmed,
                isOwner: isOwner,
                enrollVoiceprint: true,
                rematchHistory: true
            )
            let total = res.updatedSpanCount + (res.rematch?.updatedSpans ?? 0)
            let msg = total > 0 ? "已认领「\(res.targetName)」· 更新 \(total) 处" : "已认领「\(res.targetName)」"
            onClaimed(msg)
        } catch {
            self.error = error.localizedDescription
        }
    }

    private func claimInto(profile: VoiceprintProfile) async {
        guard !saving else { return }
        saving = true; error = nil
        defer { saving = false }
        do {
            let res = try await client.claimUnclaimedGuest(
                clusters: guest.clusters,
                profileID: profile.id,
                targetName: profile.name,
                isOwner: profile.isOwner,
                enrollVoiceprint: true,
                rematchHistory: true
            )
            let total = res.updatedSpanCount + (res.rematch?.updatedSpans ?? 0)
            let msg = total > 0 ? "已合并到「\(res.targetName)」· 更新 \(total) 处" : "已合并到「\(res.targetName)」"
            onClaimed(msg)
        } catch {
            self.error = error.localizedDescription
        }
    }
}
