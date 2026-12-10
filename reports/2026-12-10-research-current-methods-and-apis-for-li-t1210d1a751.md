# Research current methods and APIs for listing open application wind…

> researcher · 2026-12-10 12:07 → 2026-12-10 12:25 · 128 rounds · 11.5 min

**Task:** Research current methods and APIs for listing open application windows on macOS, specifically for an application implemented in Python and utilizing standard libraries or common third-party packages. Include how to retrieve window titles and associated application names.

---

### Summary

Native macOS APIs for querying open application windows, titles, and application names include Quartz Window Services (`CGWindowListCopyWindowInfo` in CoreGraphics), ScreenCaptureKit (`SCShareableContent` / `SCWindow`), AppKit (`NSWorkspace.runningApplications`), and the macOS Accessibility API (`AXUIElement`) [1, 2, 3, 5]. For Python applications utilizing PyObjC or third-party wrappers, the primary methods involve calling CoreGraphics or leveraging cross-platform libraries like PyWinCtl [6, 12]. Modern versions of macOS enforce strict user permissions—specifically requiring Screen Recording access for CoreGraphics window title retrieval and Accessibility permissions for UI element manipulation [15, 16, 17].

---

### Native macOS APIs and Python Implementations

#### 1. Quartz Window Services (`CGWindowListCopyWindowInfo`) via PyObjC
The CoreGraphics framework provides the `CGWindowListCopyWindowInfo` C function, which returns a collection of dictionaries containing detailed attributes for windows in the current user session [1]. 
* **Key Dictionary Fields:** The returned metadata includes `kCGWindowOwnerPID` (Process ID), `kCGWindowOwnerName` (application name), `kCGWindowName` (window title), and `kCGWindowNumber` (window ID) [7].
* **Python Usage:** Python developers can access these bindings via the `PyObjC` package (specifically the `Quartz` module) to iterate over open windows and inspect their ownership and title attributes [6].

#### 2. Accessibility API (`AXUIElement`)
The macOS Accessibility API (`ApplicationServices`) allows programmatic traversal of application UI hierarchies [5, 9].
* **Mechanism:** Using an application's Process ID (`PID`), developers can create a top-level accessibility reference via `AXUIElementCreateApplication(pid)` and query attributes like `kAXWindowsAttribute` and `kAXTitleAttribute` using `AXUIElementCopyAttributeValue` [5, 9, 11].
* **Integration:** This method is often paired with `NSWorkspace` from AppKit (via `NSWorkspace.runningApplications` or `runningApplications`) to obtain active process identifiers before querying individual window lists and titles [3, 4, 10].

#### 3. ScreenCaptureKit (`SCShareableContent`)
Modern macOS includes ScreenCaptureKit, which provides the `SCWindow` class [2]. It represents window content and exposes properties such as `Title`, `WindowId`, `Frame`, `OnScreen`, and `OwningApplication` [2].

---

### Third-Party Python Libraries

For developers seeking higher-level or cross-platform wrappers, standard and third-party options bridge Python to macOS window management:
* **PyWinCtl:** An evolution of `PyGetWindow`, PyWinCtl offers a unified cross-platform API supporting macOS, Windows, and Linux [12, 13]. On macOS, it relies on AppleScript under the hood to discover windows, retrieve titles, query active applications, and manage window geometry [12]. 
* **PyGetWindow:** While its documentation notes installation support across macOS and Linux, its original implementation is heavily Windows-centric (utilizing `Win32Window` handlers), making forks like PyWinCtl necessary for robust macOS support [13, 14].

---

### System Permissions on Modern macOS (Catalina through Sequoia)

Accessing window titles and process window lists is heavily restricted by macOS data protection guidelines:
* **Screen Recording Permissions:** Access to `kCGWindowName` via `CGWindowListCopyWindowInfo` requires Screen Recording authorization [8, 15]. If unauthorized, macOS silently withholds window titles and sets `kCGWindowSharingState` to zero without throwing a runtime error or automatically prompting the user [15]. Developers can check and request permission programmatically using `CGPreflightScreenCaptureAccess()` and `CGRequestScreenCaptureAccess()` [17].
* **Accessibility Permissions:** Utilizing the Accessibility API or tools relying on AppleScript automation requires the process to be trusted [12, 16]. Applications can verify and prompt users asynchronously for permission using `AXIsProcessTrustedWithOptions` with `kAXTrustedCheckOptionPrompt` set to true [16].

---

### Disagreements and Uncertainties

* **Library Maturity:** While `PyGetWindow` documentation references installation via `pip3` on macOS and Linux, practical implementations indicate that native macOS support is largely absent or stubbed out in the original library, necessitating the use of the `PyWinCtl` fork [13, 14]. 
* **Unverified Source Data:** Specific implementation details regarding raw dictionary keys [7], exact `NSWorkspace` behavior [3], and lower-level syntax for `PyObjC` calls [6] originate from documentation snippets that could not be fully independently verified against primary live sources during this research cycle.

## Sources

1. Quartz Window Services Reference: Functions — https://leopard-adc.pepas.com/documentation/Carbon/Reference/CGWindow_Reference/Reference/Functions.html
2. SCWindow Class (ScreenCaptureKit) | Microsoft Learn — https://learn.microsoft.com/en-us/dotnet/api/screencapturekit.scwindow?view=net-maccatalyst-27.0-10.0
3. NSRunningApplication | Apple Developer Documentation — https://developer.apple.com/documentation/appkit/nsrunningapplication  *(search result only)*
4. NSWorkspace.RunningApplications Property (AppKit) | Microsoft Learn — https://learn.microsoft.com/en-us/dotnet/api/appkit.nsworkspace.runningapplications?view=net-macos-27.0-10.0
5. AXUIElement.h — https://leopard-adc.pepas.com/documentation/Accessibility/Reference/AccessibilityLowlevel/AXUIElement_h/CompositePage.html
6. python工作区_如何在Mac上的Python中列出所有工作区中的所有窗口？ — https://blog.csdn.net/weixin_39856269/article/details/110011059  *(search result only)*
7. Optional Window List Keys | Apple Developer Documentation — https://developer.apple.com/documentation/coregraphics/optional-window-list-keys  *(search result only)*
8. Security Verification — https://developer.apple.com/forums/verify-human/verify.html?next=/forums/thread/126860
9. Apple Developer Documentation — https://developer.apple.com/documentation/applicationservices/1459374-axuielementcreateapplication  *(search result only)*
10. Apple Developer Documentation — https://developer.apple.com/documentation/appkit/nsworkspace  *(search result only)*
11. Apple Developer Documentation — https://developer.apple.com/documentation/applicationservices/1462085-axuielementcopyattributevalue  *(search result only)*
12. PyWinCtl — PyWinCtl latest documentation — https://pywinctl.readthedocs.io/en/latest/index.html
13. MacOS implementation · Issue #10 · asweigart/PyGetWindow — https://github.com/asweigart/PyGetWindow/issues/10  *(search result only)*
14. PyGetWindow — PyGetWindow  documentation — https://pygetwindow.readthedocs.io/en/latest/
15. Screen Recording Permissions in Catalina are a Mess — https://www.ryanthomson.net/articles/screen-recording-permissions-catalina-mess/
16. AXIsProcessTrustedWithOptions(_:) | Apple Developer Documentation — https://developer.apple.com/documentation/applicationservices/1459186-axisprocesstrustedwithoptions  *(search result only)*
17. How to trigger screen recording permission system modal dialog on macOS Catalina — https://stackoverflow.com/questions/57957198/how-to-trigger-screen-recording-permission-system-modal-dialog-on-macos-catalina  *(search result only)*

## Method

19 findings from 17 sources (8 read in full); 8 of 19 quotes verified against the page; 1 review cycle(s).

- What native macOS APIs allow querying open windows, window titles, and application names? · high
- How can Python use PyObjC and Quartz (CGWindowListCopyWindowInfo) to retrieve application window lists and titles? · high
- How can Python use the Accessibility API (AXUIElement) or AppleScript/NSWorkspace to list open windows and titles? · high
- What third-party Python libraries exist for macOS window management and how do they function? · high
- What system permissions (Accessibility, Screen Recording) are required on modern macOS (Catalina through Sequoia) for each window listing method? · high
