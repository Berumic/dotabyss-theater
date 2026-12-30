using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using BepInEx;
using BepInEx.Logging;
using BepInEx.Unity.IL2CPP;
using Cysharp.Threading.Tasks;
using Il2CppInterop.Runtime.Attributes;
using Project.Novel;
using UnityEngine;
using UnityEngine.AddressableAssets;
using UnityEngine.ResourceManagement.AsyncOperations;
using UnityEngine.ResourceManagement.ResourceLocations;
using UnityEngine.SceneManagement;

namespace LocalTheater;

[BepInPlugin("local.dotabyss.theater.bridge", "Local Theater Bridge", "1.2.1")]
public sealed class Bridge : BasePlugin
{
    internal static string Folder;
    internal static ManualLogSource LogSrc;
    private static System.Threading.EventWaitHandle _running;

    public override void Load()
    {
        LogSrc = Log;
        Folder = Path.Combine(Paths.GameRootPath, "Theater", "state");
        Directory.CreateDirectory(Folder);
        AddComponent<Listener>();
        _running = new System.Threading.EventWaitHandle(true, System.Threading.EventResetMode.ManualReset,
            @"Local\DotAbyssTheaterBridge");
        Log.LogInfo("Local Theater Bridge 1.2.1 ready (login-aware ping + silent catalog check + 4x concurrent story/portrait download)");
    }
}

public sealed class Listener : MonoBehaviour
{
    private const string Version = "1.2.1";
    private const int MaxConcurrent = 4;
    private const int MaxSyncChecksPerFrame = 64;

    private static readonly Regex IdRe = new("^[0-9a-f]{32}$");
    private static readonly Regex KeyRe = new("^(mas|men|hmn|hmr|evs)_[0-9a-z]{6,20}$");
    private static readonly Regex ArtKeyRe = new("^art:[0-9a-z]{6,20}$");

    private static bool IsValidDownloadKey(string k) => KeyRe.IsMatch(k) || ArtKeyRe.IsMatch(k);

    private static readonly HashSet<string> PreLoginScenes = new(StringComparer.OrdinalIgnoreCase)
    {
        "", "Boot", "Splash", "Title", "TitleLoading", "Login", "Download", "Notice", "Init", "Startup"
    };

    private float _next;
    private float _lockUntil;
    private string _last = "";

    // Background download state machine (runs safely on Unity main thread)
    private enum DlStage { Idle, ResolveAssets, ResolveVoices, DownloadKeys }
    private enum SlotPhase { CheckingSize, Downloading }

    private sealed class DlSlot
    {
        public string Key;
        public SlotPhase Phase;
        public AsyncOperationHandle<long> SizeHandle;
        public AsyncOperationHandle DlHandle;
    }

    private DlStage _dlStage = DlStage.Idle;
    private string _dlId = "";
    private readonly List<string> _dlStories = new();
    private int _dlStoryIdx;
    private readonly List<string> _dlKeys = new();
    private readonly HashSet<string> _dlKeySet = new(StringComparer.OrdinalIgnoreCase);
    private readonly List<DlSlot> _activeSlots = new(MaxConcurrent);
    private int _dlNextKeyIdx;
    private int _dlKeyDone;
    private int _dlOkKeys;
    private int _dlSkipKeys;
    private int _dlCachedKeys;
    private int _storyOkKeys;
    private int _storySkipKeys;
    private int _storyCachedKeys;
    private float _dlLastReport;

    private UniTask<Il2CppSystem.Collections.Generic.List<string>>.Awaiter _listAwaiter;
    private bool _hasListAwaiter;

    private static bool IsAddressablesReady()
    {
        try
        {
            var inst = Addressables.Instance;
            if (inst == null) return false;
            if (inst.ShouldChainRequest) return false;
            var locs = inst.m_ResourceLocators;
            return locs != null && locs.Count > 0;
        }
        catch
        {
            return false;
        }
    }

    private static bool IsDownloadReady()
    {
        try
        {
            string scene = SceneManager.GetActiveScene().name ?? "";
            if (PreLoginScenes.Contains(scene)) return false;
            return IsAddressablesReady();
        }
        catch
        {
            return false;
        }
    }

    private static bool KeyExistsInCatalog(string key)
    {
        try
        {
            var inst = Addressables.Instance;
            if (inst == null) return false;
            Il2CppSystem.Object objKey = (Il2CppSystem.String)key;
            Il2CppSystem.Collections.Generic.IList<IResourceLocation> locs;
            bool found = inst.GetResourceLocations(objKey, null, out locs);
            return found && locs != null;
        }
        catch (Exception ex)
        {
            Bridge.LogSrc?.LogWarning($"Catalog lookup failed ({key}), falling back to download check: {ex.Message}");
            return true;
        }
    }

    private void OnDestroy()
    {
        ReleaseAllSlots();
    }

    private void Update()
    {
        float now = Time.realtimeSinceStartup;
        if (_dlStage != DlStage.Idle)
        {
            StepDownload(now);
        }

        if (now < _next) return;
        _next = now + .35f;
        string req = Path.Combine(Bridge.Folder, "request.txt");
        if (!File.Exists(req)) return;
        string ack = Path.Combine(Bridge.Folder, "reply.txt");
        try
        {
            var raw = File.ReadAllText(req).Trim();
            var age = DateTime.UtcNow - File.GetLastWriteTimeUtc(req);
            File.Delete(req);
            if (age.TotalSeconds < 0 || age.TotalSeconds > 10 || string.IsNullOrEmpty(raw)) return;

            var parts = raw.Split(' ', StringSplitOptions.RemoveEmptyEntries);
            if (parts.Length < 2) return;

            // Format 1 (legacy play): <id> <storyKey>
            // Format 2 (new):         <id> play <storyKey>
            // Format 3 (download):    <id> download <key1,key2,...>
            // Format 4 (cancel):      <id> cancel
            // Format 5 (ping):        <id> ping
            string reqId = parts[0];
            if (!IdRe.IsMatch(reqId) || reqId == _last) return;
            _last = reqId;

            string p1 = parts[1].ToLowerInvariant();
            bool isCmd = p1 == "ping" || p1 == "cancel" || p1 == "download" || p1 == "play";
            string action = isCmd ? p1 : "play";
            string arg = isCmd ? (parts.Length >= 3 ? parts[2] : "") : parts[1];

            if (action == "ping")
            {
                string stateTag = IsDownloadReady() ? "home" : "loading";
                WriteAtomic(ack, $"{reqId} v{Version}:{stateTag}");
                return;
            }

            if (action == "cancel")
            {
                CancelDownload("cancelled");
                WriteAtomic(ack, reqId + " cancelled");
                return;
            }

            if (action == "download")
            {
                string res = StartDownload(reqId, arg);
                WriteAtomic(ack, reqId + " " + res);
                return;
            }

            if (action == "play")
            {
                if (!KeyRe.IsMatch(arg)) return;
                bool ready = SceneManager.GetActiveScene().name == "Home" && now > _lockUntil;
                string result = "busy";
                if (ready)
                {
                    try
                    {
                        var param = TopScene.TopParam.CreateParam(arg, false);
                        if (param == null) result = "missing";
                        else
                        {
                            var task = NovelSceneTransitionUtility.ChangeSceneAsync(param,
                                Absf.SceneLoadMode.NewScenePushHistory, Il2CppSystem.Threading.CancellationToken.None);
                            UniTaskExtensions.Forget(task);
                            _lockUntil = now + 12;
                            result = "requested";
                        }
                    }
                    catch (Exception ex)
                    {
                        result = "failed";
                        Bridge.LogSrc?.LogError("Play failed: " + ex.Message);
                    }
                }
                WriteAtomic(ack, reqId + " " + result);
            }
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { _next = now + 30; }
    }

    private string StartDownload(string reqId, string csvKeys)
    {
        if (_dlStage != DlStage.Idle) return "busy";
        if (!IsDownloadReady()) return "loading";

        var stories = new List<string>();
        foreach (var raw in csvKeys.Split(',', StringSplitOptions.RemoveEmptyEntries))
        {
            var k = raw.Trim().ToLowerInvariant();
            if (IsValidDownloadKey(k) && !stories.Contains(k))
                stories.Add(k);
        }
        if (stories.Count == 0) return "invalid";

        ReleaseAllSlots();
        _dlId = reqId;
        _dlStories.Clear();
        _dlStories.AddRange(stories);
        _dlStoryIdx = 0;
        _dlKeys.Clear();
        _dlKeySet.Clear();
        _dlNextKeyIdx = 0;
        _dlKeyDone = 0;
        _dlOkKeys = 0;
        _dlSkipKeys = 0;
        _dlCachedKeys = 0;
        _dlLastReport = 0f;
        BeginNextStory();
        return "started";
    }

    private void BeginNextStory()
    {
        while (true)
        {
            ReleaseAllSlots();
            if (_dlStoryIdx >= _dlStories.Count)
            {
                WriteDownloadState("done", "全部素材下载完成");
                _dlStage = DlStage.Idle;
                return;
            }
            string story = _dlStories[_dlStoryIdx];
            _dlKeys.Clear();
            _dlKeySet.Clear();
            _dlNextKeyIdx = 0;
            _dlKeyDone = 0;
            _storyOkKeys = 0;
            _storySkipKeys = 0;
            _storyCachedKeys = 0;

            if (story.StartsWith("art:", StringComparison.OrdinalIgnoreCase))
            {
                AppendPortraitKeys(story.Substring(4));
                if (PrepareKeysForCurrentStory(story))
                    return;
                _dlStoryIdx++;
                continue;
            }

            WriteDownloadState("resolving", $"正在解析 {story} 资源列表…");
            try
            {
                var ct = Il2CppSystem.Threading.CancellationToken.None;
                _listAwaiter = NovelAssetSizeCalculator.GetAssetKeysAsync(story, ct).GetAwaiter();
                _hasListAwaiter = true;
                _dlStage = DlStage.ResolveAssets;
                return;
            }
            catch (Exception ex)
            {
                Bridge.LogSrc?.LogWarning($"GetAssetKeysAsync failed for {story}: {ex.Message}");
                _dlStoryIdx++;
            }
        }
    }

    [HideFromIl2Cpp]
    private void AppendPortraitVariant(string id, char variant)
    {
        if (variant == 'G' || variant == 'X')
        {
            string sfx = variant.ToString();
            AddKey($"Assets/Project/LazyAssets/R18-Only/CharaStand/Novel/Prefabs/{sfx}/CharaStand{id}{sfx}.prefab");
            AddKey($"Assets/Project/LazyAssets/General/Novel/DotNovelCharaIcon/Prefabs/DotNovelCharaIcon{id}{sfx}.prefab");
            AddKey($"Assets/Project/LazyAssets/R18-Only/Icon/CharaIcon/M/{sfx}/Common_CharaIcon_M_{id}{sfx}.png");
            AddKey($"Assets/Project/LazyAssets/R18-Only/Icon/CharaIcon/L/{sfx}/Common_CharaIcon_L_{id}{sfx}.png");
            if (variant == 'G')
                AddKey($"Assets/Project/LazyAssets/R18-Only/Icon/CharaIcon/Gacha/G/Common_CharaIcon_Gacha_{id}G.png");
        }
        else
        {
            AddKey($"Assets/Project/LazyAssets/R18-Only/CharaStand/Novel/Prefabs/Sub/CharaStand{id}.prefab");
            AddKey($"Assets/Project/LazyAssets/General/Novel/DotNovelCharaIcon/Prefabs/DotNovelCharaIcon{id}.prefab");
            AddKey($"Assets/Project/LazyAssets/R18-Only/Icon/CharaIcon/M/Sub/Common_CharaIcon_M_{id}.png");
        }
    }

    [HideFromIl2Cpp]
    private void AppendPortraitKeys(string rawId)
    {
        if (string.IsNullOrEmpty(rawId)) return;
        string id = rawId.Trim().ToLowerInvariant();
        char explicitSuffix = '\0';
        if (id.Length >= 7 && (id[id.Length - 1] == 'g' || id[id.Length - 1] == 'x'))
        {
            explicitSuffix = char.ToUpperInvariant(id[id.Length - 1]);
            id = id.Substring(0, id.Length - 1);
        }

        if (explicitSuffix != '\0')
        {
            AppendPortraitVariant(id, explicitSuffix);
        }
        else
        {
            AppendPortraitVariant(id, 'G');
            AppendPortraitVariant(id, 'X');
            AppendPortraitVariant(id, '\0');
            if (id.Length == 9 && id.EndsWith("000", StringComparison.Ordinal))
            {
                string alt = id.Substring(0, 6) + "001";
                AppendPortraitVariant(alt, 'G');
                AppendPortraitVariant(alt, 'X');
            }
        }
    }

    private void AddKey(string key)
    {
        if (!string.IsNullOrEmpty(key) && _dlKeySet.Add(key))
            _dlKeys.Add(key);
    }

    private void CollectList(Il2CppSystem.Collections.Generic.List<string> list)
    {
        if (list == null) return;
        int n = list.Count;
        for (int i = 0; i < n; i++)
            AddKey(list[i]);
    }

    private void AppendLive2DAndStoryKeys(string story)
    {
        if (string.IsNullOrEmpty(story) || story.Length < 6) return;
        int under = story.IndexOf('_');
        string id = under >= 0 ? story.Substring(under + 1) : "";
        if (string.IsNullOrEmpty(id)) return;
        string l2dTag = "l2d_" + id;
        string charId = id.Length >= 9 ? id.Substring(0, 9) : "";

        // Enqueue candidate keys; silent catalog lookup filters out non-existent keys before any Addressables async op
        if (story.StartsWith("hmr_", StringComparison.OrdinalIgnoreCase))
        {
            AddKey($"Assets/Project/LazyAssets/R18-Only/Novel/ScriptableObject/{story}.asset");
            if (story.EndsWith("2", StringComparison.Ordinal))
            {
                AddKey($"Assets/Project/LazyAssets/R18-Only/Novel/MainChara/{story}/{l2dTag}/{l2dTag}.prefab");
                AddKey($"Assets/Project/LazyAssets/R18-Only/Novel/MainChara/{story}/{l2dTag}/{l2dTag}.asset");
                AddKey($"Assets/Project/LazyAssets/R18-Only/Novel/MainChara/{story}/{l2dTag}/PostProcess.asset");
            }
            if (charId.Length == 9)
            {
                AddKey($"Assets/Project/LazyAssets/R18-Only/CharaStand/Novel/Prefabs/G/CharaStand{charId}G.prefab");
                AddKey($"Assets/Project/LazyAssets/R18-Only/CharaStand/Novel/Prefabs/X/CharaStand{charId}X.prefab");
            }
        }
        else if (story.StartsWith("mas_", StringComparison.OrdinalIgnoreCase))
        {
            AddKey($"Assets/Project/LazyAssets/General/Novel/ScriptableObject/{story}.asset");
            AddKey($"Assets/Project/LazyAssets/General/Novel/Main/{story}/{l2dTag}/{l2dTag}.prefab");
            AddKey($"Assets/Project/LazyAssets/General/Novel/Main/{story}/{l2dTag}/{l2dTag}.asset");
        }
        else
        {
            AddKey($"Assets/Project/LazyAssets/General/Novel/ScriptableObject/{story}.asset");
            if (charId.Length == 9)
                AddKey($"Assets/Project/LazyAssets/R18-Only/CharaStand/Novel/Prefabs/G/CharaStand{charId}G.prefab");
        }
    }

    private void StepDownload(float now)
    {
        string story = _dlStoryIdx < _dlStories.Count ? _dlStories[_dlStoryIdx] : "";
        try
        {
            if (_dlStage == DlStage.ResolveAssets)
            {
                if (!_hasListAwaiter || !_listAwaiter.IsCompleted) return;
                _hasListAwaiter = false;
                try { CollectList(_listAwaiter.GetResult()); }
                catch (Exception ex) { Bridge.LogSrc?.LogWarning($"AssetKeys err {story}: {ex.Message}"); }

                try
                {
                    var ct = Il2CppSystem.Threading.CancellationToken.None;
                    _listAwaiter = NovelAssetSizeCalculator.GetVoiceKeysAsync(story, ct).GetAwaiter();
                    _hasListAwaiter = true;
                    _dlStage = DlStage.ResolveVoices;
                }
                catch (Exception ex)
                {
                    Bridge.LogSrc?.LogWarning($"GetVoiceKeysAsync err {story}: {ex.Message}");
                    StartKeysForCurrentStory();
                }
                return;
            }

            if (_dlStage == DlStage.ResolveVoices)
            {
                if (!_hasListAwaiter || !_listAwaiter.IsCompleted) return;
                _hasListAwaiter = false;
                try { CollectList(_listAwaiter.GetResult()); }
                catch (Exception ex) { Bridge.LogSrc?.LogWarning($"VoiceKeys err {story}: {ex.Message}"); }

                StartKeysForCurrentStory();
                return;
            }

            if (_dlStage == DlStage.DownloadKeys)
            {
                // 1) Poll all in-flight slots
                for (int i = _activeSlots.Count - 1; i >= 0; i--)
                {
                    var slot = _activeSlots[i];
                    if (slot.Phase == SlotPhase.CheckingSize)
                    {
                        bool valid = slot.SizeHandle.IsValid();
                        if (valid && !slot.SizeHandle.IsDone) continue;

                        long bytes = -1;
                        if (valid)
                        {
                            if (slot.SizeHandle.Status == AsyncOperationStatus.Succeeded)
                                bytes = slot.SizeHandle.Result;
                            try { Addressables.Release(slot.SizeHandle); } catch { }
                        }

                        if (bytes == 0)
                        {
                            _dlCachedKeys++;
                            _storyCachedKeys++;
                            _dlKeyDone++;
                            _activeSlots.RemoveAt(i);
                        }
                        else if (bytes > 0)
                        {
                            if (!BeginDownloadIntoSlot(slot))
                                _activeSlots.RemoveAt(i);
                        }
                        else
                        {
                            _dlSkipKeys++;
                            _storySkipKeys++;
                            _dlKeyDone++;
                            _activeSlots.RemoveAt(i);
                        }
                    }
                    else // SlotPhase.Downloading
                    {
                        bool valid = slot.DlHandle.IsValid();
                        if (valid && !slot.DlHandle.IsDone) continue;

                        bool ok = !valid || slot.DlHandle.Status == AsyncOperationStatus.Succeeded;
                        if (ok) { _dlOkKeys++; _storyOkKeys++; }
                        else { _dlSkipKeys++; _storySkipKeys++; }
                        if (valid) { try { Addressables.Release(slot.DlHandle); } catch { } }
                        _dlKeyDone++;
                        _activeSlots.RemoveAt(i);
                    }
                }

                // 2) Refill free slots up to MaxConcurrent (cap sync checks per frame to keep UI smooth)
                int syncChecks = 0;
                while (_dlNextKeyIdx < _dlKeys.Count && _activeSlots.Count < MaxConcurrent && syncChecks < MaxSyncChecksPerFrame)
                {
                    syncChecks++;
                    string key = _dlKeys[_dlNextKeyIdx++];
                    try
                    {
                        var sizeHandle = Addressables.GetDownloadSizeAsync(key);
                        bool valid = sizeHandle.IsValid();
                        if (!valid || sizeHandle.IsDone)
                        {
                            long bytes = -1;
                            if (valid)
                            {
                                if (sizeHandle.Status == AsyncOperationStatus.Succeeded)
                                    bytes = sizeHandle.Result;
                                try { Addressables.Release(sizeHandle); } catch { }
                            }

                            if (bytes == 0)
                            {
                                _dlCachedKeys++;
                                _storyCachedKeys++;
                                _dlKeyDone++;
                                continue;
                            }
                            if (bytes < 0)
                            {
                                _dlSkipKeys++;
                                _storySkipKeys++;
                                _dlKeyDone++;
                                continue;
                            }

                            var dlSlot = new DlSlot { Key = key, Phase = SlotPhase.Downloading };
                            if (BeginDownloadIntoSlot(dlSlot))
                                _activeSlots.Add(dlSlot);
                        }
                        else
                        {
                            _activeSlots.Add(new DlSlot
                            {
                                Key = key,
                                Phase = SlotPhase.CheckingSize,
                                SizeHandle = sizeHandle
                            });
                        }
                    }
                    catch (Exception ex)
                    {
                        Bridge.LogSrc?.LogWarning($"Size/Download key failed ({key}): {ex.Message}");
                        _dlSkipKeys++;
                        _storySkipKeys++;
                        _dlKeyDone++;
                    }
                }

                // 3) Check completion or report progress
                if (_dlNextKeyIdx >= _dlKeys.Count && _activeSlots.Count == 0)
                {
                    Bridge.LogSrc?.LogInfo(
                        $"Done {story}: ok={_storyOkKeys}, cached={_storyCachedKeys}, skip={_storySkipKeys} (total={_dlKeys.Count})");
                    _dlStoryIdx++;
                    WriteDownloadState("downloading", $"已完成 {story} ({_dlStoryIdx}/{_dlStories.Count})");
                    BeginNextStory();
                    return;
                }

                if (now - _dlLastReport > 0.30f)
                {
                    _dlLastReport = now;
                    float inFlight = 0f;
                    for (int i = 0; i < _activeSlots.Count; i++)
                    {
                        var s = _activeSlots[i];
                        if (s.Phase == SlotPhase.Downloading && s.DlHandle.IsValid())
                            inFlight += Math.Clamp(s.DlHandle.PercentComplete, 0f, 1f);
                    }
                    WriteDownloadState("downloading",
                        $"正在下载 {story} ({_dlKeyDone}/{_dlKeys.Count})", inFlight);
                }
            }
        }
        catch (Exception ex)
        {
            Bridge.LogSrc?.LogError("StepDownload error: " + ex);
            CancelDownload("error: " + ex.Message);
        }
    }

    // Returns true if the download handle is still in-flight (caller should keep slot active),
    // or false if it completed synchronously or failed (counts already updated and handle released).
    [HideFromIl2Cpp]
    private bool BeginDownloadIntoSlot(DlSlot slot)
    {
        try
        {
            Il2CppSystem.Object objKey = (Il2CppSystem.String)slot.Key;
            // IMPORTANT: autoReleaseHandle MUST be false so IsDone/Status stay valid before explicit Release
            var handle = Addressables.DownloadDependenciesAsync(objKey, false);
            bool valid = handle.IsValid();
            if (valid && !handle.IsDone)
            {
                slot.Phase = SlotPhase.Downloading;
                slot.DlHandle = handle;
                return true;
            }
            bool ok = !valid || handle.Status == AsyncOperationStatus.Succeeded;
            if (ok) { _dlOkKeys++; _storyOkKeys++; }
            else { _dlSkipKeys++; _storySkipKeys++; }
            if (valid) { try { Addressables.Release(handle); } catch { } }
            _dlKeyDone++;
            return false;
        }
        catch (Exception ex)
        {
            Bridge.LogSrc?.LogWarning($"DownloadDependenciesAsync failed ({slot.Key}): {ex.Message}");
            _dlSkipKeys++;
            _storySkipKeys++;
            _dlKeyDone++;
            return false;
        }
    }

    private void StartKeysForCurrentStory()
    {
        string story = _dlStoryIdx < _dlStories.Count ? _dlStories[_dlStoryIdx] : "";
        if (!string.IsNullOrEmpty(story) && !story.StartsWith("art:", StringComparison.OrdinalIgnoreCase))
            AppendLive2DAndStoryKeys(story);

        if (!PrepareKeysForCurrentStory(story))
        {
            _dlStoryIdx++;
            BeginNextStory();
        }
    }

    // Filters candidate keys against the Addressables catalog silently and enters DlStage.DownloadKeys.
    // Returns false when 0 catalog keys remain so caller can advance immediately without recursion.
    private bool PrepareKeysForCurrentStory(string story)
    {
        int rawCount = _dlKeys.Count;
        int missingCount = 0;
        if (rawCount > 0)
        {
            var validKeys = new List<string>(rawCount);
            for (int i = 0; i < rawCount; i++)
            {
                string k = _dlKeys[i];
                if (KeyExistsInCatalog(k))
                    validKeys.Add(k);
                else
                    missingCount++;
            }
            _dlKeys.Clear();
            _dlKeys.AddRange(validKeys);
            _dlSkipKeys += missingCount;
            _storySkipKeys += missingCount;
        }

        if (_dlKeys.Count == 0)
        {
            Bridge.LogSrc?.LogInfo($"Skip {story}: 0 catalog keys (filtered {missingCount})");
            return false;
        }

        Bridge.LogSrc?.LogInfo($"Download {story}: {_dlKeys.Count} valid keys (filtered {missingCount} missing)");
        _dlNextKeyIdx = 0;
        _dlKeyDone = 0;
        _dlLastReport = 0f;
        _dlStage = DlStage.DownloadKeys;
        WriteDownloadState("downloading", $"开始下载 {story} (共 {_dlKeys.Count} 项)");
        return true;
    }

    private void ReleaseAllSlots()
    {
        for (int i = 0; i < _activeSlots.Count; i++)
        {
            var s = _activeSlots[i];
            try
            {
                if (s.Phase == SlotPhase.CheckingSize)
                {
                    if (s.SizeHandle.IsValid()) Addressables.Release(s.SizeHandle);
                }
                else
                {
                    if (s.DlHandle.IsValid()) Addressables.Release(s.DlHandle);
                }
            }
            catch { }
        }
        _activeSlots.Clear();
    }

    private void CancelDownload(string msg)
    {
        ReleaseAllSlots();
        _dlStage = DlStage.Idle;
        _hasListAwaiter = false;
        WriteDownloadState(msg != null && msg.StartsWith("error:") ? "error" : "cancelled", msg);
    }

    private void WriteDownloadState(string state, string message, float inFlightFrac = 0f)
    {
        try
        {
            string story = _dlStoryIdx < _dlStories.Count ? _dlStories[_dlStoryIdx] : "";
            float storyFrac = _dlKeys.Count > 0
                ? Math.Clamp((_dlKeyDone + Math.Clamp(inFlightFrac, 0f, Math.Max(1, _activeSlots.Count))) / _dlKeys.Count, 0f, 1f)
                : 0f;
            float totalPct = _dlStories.Count > 0
                ? Math.Clamp((_dlStoryIdx + (state == "done" ? 0f : storyFrac)) / _dlStories.Count, 0f, 1f)
                : 1f;
            if (state == "done") totalPct = 1f;
            string json = "{" +
                $"\"id\":\"{Esc(_dlId)}\"," +
                $"\"state\":\"{Esc(state)}\"," +
                $"\"story\":\"{Esc(story)}\"," +
                $"\"done\":{_dlStoryIdx}," +
                $"\"total\":{_dlStories.Count}," +
                $"\"keyDone\":{_dlKeyDone}," +
                $"\"keyTotal\":{_dlKeys.Count}," +
                $"\"ok\":{_dlOkKeys}," +
                $"\"skip\":{_dlSkipKeys}," +
                $"\"cached\":{_dlCachedKeys}," +
                $"\"percent\":{totalPct.ToString("0.000", CultureInfo.InvariantCulture)}," +
                $"\"message\":\"{Esc(message)}\"" +
                "}";
            WriteAtomic(Path.Combine(Bridge.Folder, "download.json"), json);
        }
        catch { }
    }

    private static string Esc(string s) => (s ?? "").Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\r", "").Replace("\n", " ");

    private static readonly UTF8Encoding Utf8NoBom = new(false);

    private static void WriteAtomic(string path, string content)
    {
        string tmp = path + ".tmp";
        File.WriteAllText(tmp, content, Utf8NoBom);
        try
        {
            File.Move(tmp, path, true);
        }
        catch
        {
            if (File.Exists(path)) File.Delete(path);
            File.Move(tmp, path);
        }
    }
}
