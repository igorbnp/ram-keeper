import QtQuick
import QtQuick.Controls
import QtQuick.Controls as Controls
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui
import "Model.js" as Model

// The bar slot and the panel behind it.
//
// The bar shows one number — how much memory is free — plus a glyph that
// changes with the pressure state. Everything else lives in the panel, so the
// bar stays quiet enough to live on a 7GB machine without becoming the thing
// the user has to look at.
Panel {
  id: root
  moduleName: "io.github.igorbnp.ram-keeper"
  ipcTarget: "io.github.igorbnp.ram-keeper"
  // manageIpc: false hands the single per-target IpcHandler to the Service,
  // which declares the union of panel verbs (open/close/show/hide/toggle) and
  // daemon verbs (status/refresh/relieve/sweep/pause/snooze/resume) in ONE place.
  manageIpc: false

  readonly property var keeper: root.bar && root.bar.shell
    && typeof root.bar.shell.serviceFor === "function"
    ? root.bar.shell.serviceFor("io.github.igorbnp.ram-keeper") : null

  readonly property var snap: root.keeper && root.keeper.loaded ? root.keeper.snapshot : ({})

  readonly property string state: snap.state || "unknown"
  readonly property bool showPercent: root.setting("showPercent", true) === true
  readonly property bool loaded: !!(root.keeper && root.keeper.loaded)
  readonly property bool busy: !!(root.keeper && root.keeper.busy)
  readonly property bool daemonUp: !!(root.keeper && root.keeper.daemonUp)
  readonly property bool pausedOrSnoozed: !!(root.keeper && (root.keeper.pausedByUser || root.keeper.snoozed))
  readonly property bool daemonOff: root.pausedOrSnoozed || (root.loaded && !root.daemonUp)
  readonly property bool ctlBusy: !!(root.keeper && root.keeper.daemonCtlBusy)
  readonly property bool modePending: !!(root.keeper && root.keeper.observationPending)
  readonly property string mode: root.keeper && root.daemonUp && !root.modePending
    ? root.keeper.observationMode : "unknown"
  readonly property bool observing: root.mode === "observe"
  readonly property bool canChangeMode: root.actionsReady && root.daemonUp
    && root.mode !== "unknown" && !root.ctlBusy && !root.busy && !root.modePending
  readonly property var decision: root.detailsOpen && root.keeper
    ? (root.keeper.previewDecision || (root.loaded && root.mode !== "unknown"
      && root.snap.checked_at === root.keeper.observationHeartbeat
      && Model.observationMode(root.snap) === root.mode
      ? Model.snapshotDecision(root.snap) : null)) : null
  readonly property bool manualPreview: !!(root.keeper && root.keeper.previewDecision)
  readonly property double liveNow: {
    var tick = root.keeper ? root.keeper.pollTicks : 0
    void tick
    return Date.now() / 1000
  }
  readonly property var forecast: root.loaded
    ? Model.forecastForSnapshot(root.snap) : null
  readonly property var sessionImpact: root.loaded
    ? Model.sessionImpactRow(root.snap, root.liveNow) : null

  // Keep the everyday view cheap: don't build or sort process lists until asked.
  readonly property bool detailsOpen: detailsButton.checked
  readonly property var processRows: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
    ? Model.reclaimableGroups(root.snap, 8) : []
  readonly property var protectedRows: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
    ? Model.protectedGroups(root.snap) : []
  readonly property var swapDetails: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
    ? Model.swapRows(root.snap) : []

  // True once the service object exists. Every control that calls into it must
  // gate on this, not on `!busy`: a null keeper makes `busy` false, so the busy
  // guard alone leaves the button enabled and the handler throws.
  readonly property bool actionsReady: root.keeper !== null && root.keeper !== undefined

  // `vertical` lives on BarWidget, not on Ui/Panel — this widget extends Panel,
  // so root.vertical does not exist and silently evaluates false.
  readonly property bool verticalBar: root.bar ? root.bar.vertical : false

  readonly property color foreground: root.bar ? root.bar.barForeground : Color.foreground
  readonly property color accentColor: root.bar && root.bar.accentColor
    ? root.bar.accentColor : Color.accent
  readonly property color urgentColor: root.bar && root.bar.urgent ? root.bar.urgent : Color.urgent

  // Urgency drives colour everywhere in the panel; the bar glyph is the only
  // place we tint, so a healthy machine is visually quiet.
  readonly property color stateColor: Model.isUrgent(state)
    ? root.urgentColor
    : (Model.isWarning(state) ? Qt.darker(root.accentColor, 1.25) : root.foreground)

  readonly property string glyph: Model.stateGlyph(state)
  readonly property string percentText: loaded ? Model.freePercentLabel(snap) : "--"
  readonly property string barLabelText: loaded ? Model.barLabel(snap) : "--"
  // Exact byte ratio drives the scale, not the rounded text. The validated
  // snapshot must supply both bytes and percent; bad readings show no scale.
  readonly property bool measurementReady: root.loaded && !Model.isUnknown(root.state)
    && root.snap.memory_reading_valid !== false && root.percentText !== "--%"
    && typeof root.snap.mem_available === "number" && isFinite(root.snap.mem_available)
    && typeof root.snap.mem_total === "number" && isFinite(root.snap.mem_total)
    && root.snap.mem_total > 0 && root.snap.mem_available >= 0
    && root.snap.mem_available <= root.snap.mem_total
    && typeof root.snap.free_percent === "number"
    && Math.abs(root.snap.free_percent - 100 * root.snap.mem_available / root.snap.mem_total) <= 0.051
  readonly property real availableRatio: root.measurementReady
    ? root.snap.mem_available / root.snap.mem_total : 0
  readonly property color meterColor: Model.isUrgent(root.state)
    ? root.urgentColor : root.accentColor
  readonly property color actionColor: Qt.rgba(root.accentColor.r, root.accentColor.g,
                                               root.accentColor.b, 1)
  readonly property color actionInk: {
    // Choose whichever of black/white has higher WCAG contrast on the actual
    // opaque theme accent. This also works for bright and dim user palettes.
    var c = root.actionColor
    var r = c.r <= 0.04045 ? c.r / 12.92 : Math.pow((c.r + 0.055) / 1.055, 2.4)
    var g = c.g <= 0.04045 ? c.g / 12.92 : Math.pow((c.g + 0.055) / 1.055, 2.4)
    var b = c.b <= 0.04045 ? c.b / 12.92 : Math.pow((c.b + 0.055) / 1.055, 2.4)
    var luminance = 0.2126 * r + 0.7152 * g + 0.0722 * b
    return luminance >= 0.179 ? "#000000" : "#ffffff"
  }

  // Free memory is the headline: the number the user actually cares about is
  // "how much room do I have", not "how much am I using".
  //
  // Sizing note: "100% " plus a Nerd Font glyph paints ~50px at this theme's
  // 11px base, while Style.space(30) is only 28px. Nothing in the widget
  // chain clips, so an undersized slot lets the text overflow and collide with
  // the neighbouring bar modules. A vertical bar has no room for text at all, so
  // it gets the bare glyph.
  readonly property real barWidth: (showPercent && !verticalBar)
    ? Style.bar.iconSlot * 2
    : Style.bar.iconSlot

  // The bar reads this to place the open-panel indicator under a widget that
  // paints text rather than a centred glyph (see power/Panel.qml).
  readonly property real openPanelIndicatorWidth:
    (showPercent && !verticalBar) ? button.glyphPaintedWidth : 0

  function togglePercent() {
    root.settings = Object.assign({}, root.settings, { showPercent: !root.showPercent })
    if (root.bar && root.bar.shell && typeof root.bar.shell.updateEntryInline === "function")
      root.bar.shell.updateEntryInline(root.moduleName, root.settings)
  }

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  // ---------------------------------------------------------------------
  // Bar button
  // ---------------------------------------------------------------------

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    slotSize: root.barWidth
    text: root.glyph
    labelText: (root.showPercent && !root.verticalBar) ? root.barLabelText : ""
    tooltipText: root.loaded ? Model.barTooltip(root.snap, root.liveNow) : "Measuring memory…"
    onPressed: function(b) {
      if (b === Qt.RightButton) root.togglePercent()
      else root.toggle()
    }
  }

  // ---------------------------------------------------------------------
  // Panel
  // ---------------------------------------------------------------------

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(400))
    contentHeight: panel.fittedContentHeight(column.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      objectName: "memoryPanelKeys"
      property bool disclosureKeyHeld: false
      anchors.fill: parent
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      // The shell reserves Tab/Escape for navigation. Listen to its text-key
      // signal instead of replacing the shell's shared key dispatcher.
      Connections {
        target: keyCatcher
        ignoreUnknownSignals: true
        function onTextKey(text, modifiers) {
          if (text === "d" && modifiers === Qt.NoModifier && !keyCatcher.disclosureKeyHeld) {
            keyCatcher.disclosureKeyHeld = true
            detailsButton.toggle()
          }
        }
      }
      Keys.onReleased: function(event) {
        if (event.key === Qt.Key_D) keyCatcher.disclosureKeyHeld = false
      }
      onActiveFocusChanged: if (!activeFocus) disclosureKeyHeld = false
      Keys.onUpPressed: flickable.contentY = Math.max(0, flickable.contentY - 40)
      Keys.onDownPressed: {
        var maxY = Math.max(0, flickable.contentHeight - flickable.height)
        flickable.contentY = Math.min(maxY, flickable.contentY + 40)
      }
      Keys.onPressed: function(event) {
        var maxY = Math.max(0, flickable.contentHeight - flickable.height)
        if (event.key === Qt.Key_PageUp) {
          flickable.contentY = Math.max(0, flickable.contentY - flickable.height * 0.8)
          event.accepted = true
        } else if (event.key === Qt.Key_PageDown) {
          flickable.contentY = Math.min(maxY, flickable.contentY + flickable.height * 0.8)
          event.accepted = true
        }
      }

      Flickable {
        id: flickable
        anchors.fill: parent
        contentHeight: column.implicitHeight
        boundsBehavior: Flickable.StopAtBounds
        flickableDirection: Flickable.VerticalFlick
        clip: true

        ScrollBar.vertical: ScrollBar {
          policy: flickable.contentHeight > flickable.height
            ? ScrollBar.AsNeeded : ScrollBar.AlwaysOff
        }

        Column {
          id: column
          width: parent.width
          spacing: Style.space(12)

        // ------------------------------------------ calibrated instrument
        // One brand line, one live measurement, one exact scale. Secondary
        // memory buckets and diagnostic data remain below the disclosure.
        Item {
          width: parent.width
          height: Math.max(brand.implicitHeight, daemonToggle.implicitHeight)

          Text {
            id: brand
            anchors.left: parent.left
            anchors.right: daemonToggle.left
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            text: "RAM KEEPER"
            textFormat: Text.PlainText
            color: root.foreground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            font.letterSpacing: 1.8
            font.weight: Font.DemiBold
            elide: Text.ElideRight
          }

          PanelActionButton {
            id: daemonToggle
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            iconText: "󰐥"
            tooltipText: !root.actionsReady ? "Not connected"
              : (root.daemonUp
                ? (root.observing ? "Observation daemon is running"
                  : (root.mode === "active" ? "Automatic reclaim is enabled" : "Daemon running · mode unconfirmed"))
                : "Daemon is paused or not running")
            foreground: root.daemonUp ? root.foreground : root.urgentColor
            hoverColor: root.daemonUp ? root.foreground : root.urgentColor
            enabled: root.actionsReady && !root.ctlBusy && !root.modePending
            onClicked: {
              if (!root.keeper) return
              root.daemonUp ? root.keeper.stopDaemon() : root.keeper.startDaemon()
            }
          }
        }

        Item {
          width: parent.width
          height: Math.max(readout.implicitHeight, stateInfo.implicitHeight)

          Column {
            id: readout
            width: parent.width * 0.53
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            spacing: 0

            Text {
              width: parent.width
              text: root.measurementReady ? root.percentText : "—"
              textFormat: Text.PlainText
              color: root.measurementReady ? root.meterColor : root.foreground
              font.family: Style.font.family
              font.pixelSize: Math.max(Style.font.displayLarge, Style.font.body * 4.5)
              font.weight: Font.DemiBold
              fontSizeMode: Text.HorizontalFit
              minimumPixelSize: Style.font.body
            }
            Text {
              width: parent.width
              text: "AVAILABLE RAM"
              textFormat: Text.PlainText
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              font.letterSpacing: 1.6
              wrapMode: Text.WordWrap
              font.weight: Font.DemiBold
            }
          }

          Column {
            id: stateInfo
            anchors.left: readout.right
            anchors.leftMargin: Style.space(10)
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(3)

            Rectangle {
              width: Math.min(parent.width, stateText.implicitWidth + Style.space(26))
              height: stateText.implicitHeight + Style.space(8)
              radius: Style.space(3)
              color: Qt.rgba(root.meterColor.r, root.meterColor.g,
                             root.meterColor.b, root.measurementReady ? 0.12 : 0.04)
              border.width: 1
              border.color: Qt.rgba(root.meterColor.r, root.meterColor.g, root.meterColor.b, 0.45)
              visible: root.loaded
              Row {
                anchors.fill: parent
                anchors.margins: Style.space(5)
                spacing: Style.space(5)
                Rectangle {
                  width: Style.space(6)
                  height: width
                  radius: width / 2
                  anchors.verticalCenter: parent.verticalCenter
                  color: root.measurementReady ? root.meterColor : root.foreground
                }
                Text {
                  id: stateText
                  width: Math.max(0, parent.width - Style.space(11))
                  anchors.verticalCenter: parent.verticalCenter
                  text: !root.measurementReady ? "No reading"
                    : ((!root.daemonUp || root.pausedOrSnoozed ? "Last reading · " : "")
                      + Model.stateLabel(root.state))
                  textFormat: Text.PlainText
                  color: root.foreground
                  font.family: Style.font.family
                  font.pixelSize: Style.font.caption
                  font.weight: Font.DemiBold
                  wrapMode: Text.Wrap
                }
              }
            }

            Text {
              width: parent.width
              visible: root.measurementReady
              text: Model.formatBytes(root.snap.mem_available)
              textFormat: Text.PlainText
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.body * 1.5
              font.weight: Font.DemiBold
              wrapMode: Text.Wrap
            }
            Text {
              width: parent.width
              text: root.measurementReady
                ? "of " + Model.formatBytes(root.snap.mem_total) + " total"
                : (root.loaded ? "Measurement unavailable" : "Measuring memory…")
              textFormat: Text.PlainText
              color: root.foreground
              opacity: 0.82
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
              wrapMode: Text.Wrap
            }
          }
        }

        // A calibrated 0–100% ruler with 5% minor marks and 25% major marks.
        // None of its marks are risk limits; the engine does not currently
        // expose its configured target, and we never fabricate one.
        Item {
          id: availableRuler
          objectName: "availableRuler"
          width: parent.width
          height: scaleLabels.height + track.height + Style.space(19)
          visible: root.measurementReady
          Accessible.name: root.percentText + " of RAM available"

          Rectangle {
            id: track
            objectName: "availableScaleTrack"
            x: Style.space(5)
            y: Style.space(2)
            width: Math.max(0, parent.width - Style.space(10))
            height: Style.space(18)
            radius: Style.space(2)
            color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.09)
            border.width: 1
            border.color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.16)
            clip: true

            Rectangle {
              objectName: "availableScaleFill"
              width: parent.width * root.availableRatio
              height: parent.height
              radius: parent.radius
              color: Qt.rgba(root.meterColor.r, root.meterColor.g, root.meterColor.b, 0.78)
            }
          }

          // A precise hairline marker projects from the filled reserve.
          Rectangle {
            x: track.x + track.width * root.availableRatio - width / 2
            y: 0
            width: Style.space(2)
            height: track.height + Style.space(6)
            radius: 1
            color: root.meterColor
          }

          // Ticks use positions, not widths with cumulative rounding.
          Repeater {
            model: 21
            Rectangle {
              required property int index
              x: track.x + track.width * index / 20
              y: track.y + track.height + Style.space(5)
              width: 1
              height: index % 5 === 0 ? Style.space(8) : Style.space(4)
              color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b,
                             index % 5 === 0 ? 0.7 : 0.30)
            }
          }

          Item {
            id: scaleLabels
            y: track.y + track.height + Style.space(15)
            width: parent.width
            height: Style.font.caption * 1.25
            Repeater {
              model: 5
              Text {
                required property int index
                x: Math.max(0, Math.min(parent.width - implicitWidth,
                   track.x + track.width * index / 4 - implicitWidth / 2))
                text: (index * 25) + "%"
                textFormat: Text.PlainText
                color: root.foreground
                opacity: 0.80
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
              }
            }
          }
        }

        // Preserve the exact pressure forecast/cause, including live horizon;
        // neither an ordinary stopped daemon nor a failed reading hides it.
        Text {
          width: parent.width
          visible: root.measurementReady && root.forecast && root.forecast.isWarning
          text: root.forecast ? root.forecast.text : ""
          textFormat: Text.PlainText
          color: root.stateColor
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        Text {
          width: parent.width
          visible: (root.busy && !root.modePending) || (root.actionsReady && !!root.keeper.lastResult)
          text: root.busy
            ? (root.keeper.activeAction === "preview" || root.keeper.activeAction === "preview-cache"
                ? "Reading reclaim plan…" : "Reclaiming memory…")
            : (root.keeper ? root.keeper.lastResult : "")
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        // The protection state and any error must stay outside the disclosure.
        Text {
          width: parent.width
          visible: root.loaded
          text: root.modePending ? (root.busy ? "Saving mode · waiting for confirmation…"
              : "Waiting for the daemon to confirm mode…")
            : root.observing
              ? ("OBSERVATION  /  Last reported mode"
                + (root.measurementReady ? "" : " · memory reading unavailable"))
              : root.mode === "unknown" && root.daemonUp
                ? "Reclaim mode unconfirmed · preview only"
                : Model.watchLine(root.snap, root.daemonUp, root.liveNow)
                  + (root.mode === "unknown" ? " · preview only" : "")
          textFormat: Text.PlainText
          color: root.daemonUp ? root.foreground : root.urgentColor
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        Text {
          width: parent.width
          visible: root.actionsReady && !!root.keeper.lastError
          text: root.keeper ? root.keeper.lastError : ""
          textFormat: Text.PlainText
          color: root.urgentColor
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        Text {
          width: parent.width
          visible: root.loaded && root.sessionImpact !== null && !!root.sessionImpact.lastLabel
          text: root.sessionImpact && root.sessionImpact.lastLabel
            ? (root.observing ? "LAST ACTUAL INTERVENTION  /  " : "LAST INTERVENTION  /  ")
              + root.sessionImpact.lastLabel : ""
          textFormat: Text.PlainText
          color: root.foreground
          opacity: 0.85
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }

        Row {
          width: parent.width
          spacing: Style.space(8)

          Controls.Button {
            id: relieveButton
            objectName: "memoryPrimary"
            width: (parent.width - Style.space(8)) * 0.60
            implicitHeight: Style.space(40)
            text: root.keeper && (root.keeper.activeAction === "relieve"
                  || root.keeper.activeAction === "preview") ? "Working…"
              : (root.mode === "active" ? "Free memory now" : "Preview reclaim")
            enabled: root.actionsReady && !root.busy && !root.modePending
            hoverEnabled: true
            Accessible.description: root.mode === "active"
              ? "Ask the daemon to reclaim memory."
              : "Read the reclaim plan without changing memory."
            onClicked: {
              if (!root.keeper) return
              if (root.mode === "active") root.keeper.relieve()
              else root.keeper.preview(false)
            }
            contentItem: Text {
              text: relieveButton.text
              textFormat: Text.PlainText
              color: relieveButton.enabled ? root.actionInk : root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
              font.weight: Font.DemiBold
              horizontalAlignment: Text.AlignHCenter
              verticalAlignment: Text.AlignVCenter
              elide: Text.ElideRight
            }
            background: Rectangle {
              radius: Style.space(3)
              color: relieveButton.enabled ? root.actionColor
                : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
              border.width: relieveButton.visualFocus ? 2 : 1
              border.color: relieveButton.visualFocus || relieveButton.down || relieveButton.hovered
                ? (relieveButton.enabled ? root.actionInk : root.foreground) : "transparent"
            }
          }

          Controls.Button {
            id: detailsButton
            objectName: "memoryDetails"
            width: parent.width - Style.space(8) - relieveButton.width
            height: relieveButton.height
            checkable: true
            hoverEnabled: true
            text: checked ? "Hide details" : "Show details"
            Accessible.description: "Pressure, processes and manual controls. Shortcut: D."
            onCheckedChanged: if (!checked) flickable.contentY = 0
            Keys.onReturnPressed: toggle()
            Keys.onEnterPressed: toggle()

            contentItem: Text {
              text: detailsButton.text
              textFormat: Text.PlainText
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
              font.underline: true
              horizontalAlignment: Text.AlignHCenter
              verticalAlignment: Text.AlignVCenter
              elide: Text.ElideRight
            }
            background: Rectangle {
              radius: Style.space(3)
              color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b,
                             detailsButton.down ? 0.15 : detailsButton.hovered ? 0.08 : 0)
              border.width: detailsButton.visualFocus ? 2 : 0
              border.color: root.accentColor
            }
          }
        }

        PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen
          text: "RECLAIM MODE"
          foreground: root.foreground
        }

        Text {
          width: parent.width
          visible: root.detailsOpen
          text: root.modePending ? "Mode change in progress. Waiting for confirmation."
            : root.observing ? "Last reported mode: observation. Ram Keeper measures and plans without requesting reclaim; previews are always read-only."
            : root.mode === "active" ? "Last reported mode: automatic reclaim. Observation lets you inspect requests first."
            : "Mode is unconfirmed. Only read-only previews are available."
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        Button {
          objectName: "memoryMode"
          visible: root.detailsOpen && (root.mode !== "unknown" || root.modePending)
          width: parent.width
          text: root.modePending ? "Changing mode…"
            : (root.observing ? "Enable automatic reclaim" : "Enter observation mode")
          enabled: root.canChangeMode
          foreground: root.foreground
          accent: root.accentColor
          onClicked: if (root.keeper) root.keeper.setObservationMode(!root.observing)
        }

        PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen
          text: "WHY THIS DECISION"
          foreground: root.foreground
        }

        Text {
          width: parent.width
          visible: root.detailsOpen
          text: root.decision
            ? ((root.manualPreview ? "Manual preview · " : "Latest decision · ")
              + root.decision.reasonLabel)
            : "No current decision available. Preview reclaim to inspect a plan."
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        Text {
          width: parent.width
          visible: root.detailsOpen && root.decision !== null
          text: root.decision
            ? (root.decision.plannedBytes === 0
              ? "No request planned."
              : ("Budget " + Model.formatBytes(root.decision.requestedBytes)
                + " · planned " + Model.formatBytes(root.decision.plannedBytes)
                + ". Planned requests are not measured gains.")) : ""
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }

        Text {
          width: parent.width
          visible: root.detailsOpen && root.decision !== null && !!root.decision.blockedLabel
          text: root.decision ? root.decision.blockedLabel : ""
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }

        Repeater {
          model: root.decision ? root.decision.targets : []
          Row {
            required property var modelData
            width: column.width
            spacing: Style.space(6)
            Text {
              width: parent.width - planBytes.implicitWidth - parent.spacing
              text: modelData.label + (modelData.kind === "cache" ? " · cache" : " · app memory")
              textFormat: Text.PlainText
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              wrapMode: Text.Wrap
            }
            Text {
              id: planBytes
              text: Model.formatBytes(modelData.requestedBytes)
              textFormat: Text.PlainText
              color: root.foreground
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
            }
          }
        }

        Text {
          width: parent.width
          visible: root.detailsOpen && root.decision !== null
            && root.decision.targetCount > root.decision.targets.length
          text: root.decision
            ? ((root.decision.targetCount - root.decision.targets.length) + " more planned targets") : ""
          textFormat: Text.PlainText
          color: root.foreground
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.Wrap
        }

        PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

        // ------------------------------------------------- what is using RAM
        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen
          text: "MEMORY BREAKDOWN"
          foreground: root.foreground
        }

        Text {
          visible: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
            && root.snap.memory_breakdown_valid === false
          width: parent.width
          text: "Memory breakdown unavailable"
          textFormat: Text.PlainText
          color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.65)
          font.family: Style.font.family
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.Wrap
        }

        // The strip uses physical buckets; unused is not the headline MemAvailable.
        Item {
          visible: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
            && root.snap.memory_breakdown_valid !== false
          width: parent.width
          height: Style.space(14)

          Rectangle {
            id: strip
            anchors.fill: parent
            radius: Style.cornerRadius
            color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.08)
            clip: true

            Row {
              anchors.fill: parent
              spacing: 0

              Repeater {
                model: root.loaded && !Model.isUnknown(root.state) ? Model.memoryPercentages(root.snap) : []

                Rectangle {
                  required property var modelData
                  width: strip.width * modelData.fraction
                  height: strip.height
                  color: modelData.tone === "apps"
                    ? root.accentColor
                    : (modelData.tone === "cache"
                        ? Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.35)
                        : "transparent")
                }
              }
            }
          }
        }

        // Wrap the legend rather than clipping its final value on a narrow panel.
        Flow {
          visible: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
            && root.snap.memory_breakdown_valid !== false
          width: parent.width
          spacing: Style.space(12)

          Repeater {
            model: root.loaded && !Model.isUnknown(root.state) ? Model.memorySegments(root.snap) : []

            Row {
              required property var modelData
              spacing: Style.space(5)

              Rectangle {
                width: Style.space(7)
                height: Style.space(7)
                radius: 2
                anchors.verticalCenter: parent.verticalCenter
                color: modelData.tone === "apps"
                  ? root.accentColor
                  : (modelData.tone === "cache"
                      ? Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.5)
                      : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.2))
              }

              Text {
                text: modelData.label + " " + Model.formatBytes(modelData.bytes)
                textFormat: Text.PlainText
                color: root.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                anchors.verticalCenter: parent.verticalCenter
              }
            }
          }
        }

        Button {
          visible: root.detailsOpen
          width: parent.width
          text: root.keeper && (root.keeper.activeAction === "sweep"
                || root.keeper.activeAction === "preview-cache") ? "Working…"
            : (root.mode === "active" ? "Drop cache" : "Preview cache")
          enabled: root.actionsReady && !root.busy && !root.modePending
          foreground: root.foreground
          accent: root.accentColor
          onClicked: {
            if (!root.keeper) return
            if (root.mode === "active") root.keeper.sweep()
            else root.keeper.preview(true)
          }
        }

        // ---------------------------------------------- F2: snooze / pause
        Row {
          width: parent.width
          spacing: Style.space(8)
          visible: root.detailsOpen && root.actionsReady

          Button {
            width: (parent.width - Style.space(8) * 2) / 3
            text: "Snooze 30m"
            enabled: root.actionsReady && !root.ctlBusy && !root.modePending
            foreground: root.foreground
            accent: root.accentColor
            onClicked: if (root.keeper) root.keeper.snoozeDaemon(30)
          }

          Button {
            width: (parent.width - Style.space(8) * 2) / 3
            text: "Snooze 1h"
            enabled: root.actionsReady && !root.ctlBusy && !root.modePending
            foreground: root.foreground
            accent: root.accentColor
            onClicked: if (root.keeper) root.keeper.snoozeDaemon(60)
          }

          Button {
            width: (parent.width - Style.space(8) * 2) / 3
            text: root.pausedOrSnoozed ? "Resume" : (root.daemonOff ? "Start" : "Pause")
            enabled: root.actionsReady && !root.ctlBusy && !root.modePending
            foreground: root.daemonOff ? root.accentColor : root.foreground
            accent: root.accentColor
            onClicked: {
              if (!root.keeper) return
              if (root.daemonOff) root.keeper.startDaemon()
              else root.keeper.pauseDaemon()
            }
          }
        }

        Text {
          width: parent.width
          visible: root.detailsOpen && root.pausedOrSnoozed
          text: {
            var ps = Model.parsePauseState(root.snap, root.liveNow)
            if (ps.paused) return ps.label
            if (root.keeper && root.keeper.snoozeRemaining > 0) {
              return "Snoozed · resumes in " + Model.horizonLabel(root.keeper.snoozeRemaining)
            }
            return "Automatic protection is paused"
          }
          textFormat: Text.PlainText
          color: Qt.darker(root.foreground, 1.35)
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          horizontalAlignment: Text.AlignHCenter
          wrapMode: Text.WordWrap
        }

        PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

        // ------------------------------------------------------- pressure
        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen
          text: "PRESSURE"
          foreground: root.foreground
        }

        Item {
          width: parent.width
          height: Style.font.body * 1.7
          visible: root.detailsOpen && root.loaded && root.forecast !== null

          readonly property color fcColor: {
            if (!root.forecast) return root.foreground
            if (root.forecast.isWarning && root.forecast.urgency === "imminent") return root.urgentColor
            return root.forecast.isWarning
              ? Qt.darker(root.accentColor, 1.2) : Qt.darker(root.foreground, 1.35)
          }

          Text {
            id: forecastTitle
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            text: "Forecast"
            textFormat: Text.PlainText
            color: root.foreground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            anchors.left: forecastTitle.right
            anchors.leftMargin: Style.space(8)
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            horizontalAlignment: Text.AlignRight
            text: root.forecast ? root.forecast.text : ""
            textFormat: Text.PlainText
            color: parent.fcColor
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
            elide: Text.ElideRight
          }
        }

        Item {
          width: parent.width
          height: Style.font.body * 1.7

          visible: root.detailsOpen
          readonly property var psi: root.loaded ? Model.psiRow(root.snap.psi) : ({ stallPercent: 0, severity: "ok" })
          readonly property color psiColor: psi.severity === "critical" ? root.urgentColor
            : (psi.severity === "warning" || psi.severity === "notice"
                ? Qt.darker(root.accentColor, 1.2) : root.foreground)

          Text {
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            text: "Memory stall"
            textFormat: Text.PlainText
            color: root.foreground
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            text: root.loaded
              ? Model.psiLabel(parent.psi) + (parent.psi.stallPercent > 0 ? " of the last minute" : "")
              : "—"
            textFormat: Text.PlainText
            color: parent.psiColor
            font.family: Style.font.family
            font.pixelSize: Style.font.bodySmall
          }
        }

        // ---------------------------------------------------------- swap
        Repeater {
          model: root.swapDetails

          Item {
            required property var modelData
            width: column.width
            height: Style.font.body * 2.2

            Item {
              id: swapHeaderRow
              anchors.top: parent.top
              width: parent.width
              height: Style.font.body * 1.4

              Text {
                anchors.left: parent.left
                anchors.right: swapSizeText.left
                anchors.rightMargin: Style.space(8)
                anchors.verticalCenter: parent.verticalCenter
                text: modelData.label
                textFormat: Text.PlainText
                color: modelData.isConcern ? root.urgentColor : root.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                elide: Text.ElideRight
              }

              Text {
                id: swapSizeText
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                text: Model.formatBytes(modelData.bytes) + " / " + Model.formatBytes(modelData.size)
                textFormat: Text.PlainText
                color: modelData.isConcern ? root.urgentColor
                  : (modelData.isZram ? Qt.darker(root.foreground, 1.4) : root.foreground)
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
              }
            }

            // F3: swap mini-bar contrasting fast zram vs slow disk swap.
            Rectangle {
              id: swapBarBg
              anchors.top: swapHeaderRow.bottom
              anchors.topMargin: Style.space(2)
              width: parent.width
              height: Style.space(4)
              radius: 2
              color: Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.08)
              clip: true

              Rectangle {
                width: swapBarBg.width * Math.max(0, Math.min(1, modelData.fraction))
                height: swapBarBg.height
                radius: 2
                color: modelData.isConcern
                  ? root.urgentColor
                  : (modelData.isZram
                      ? Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.35)
                      : root.accentColor)
              }
            }
          }
        }

        Text {
          width: parent.width
          visible: !Model.isUnknown(root.state) && root.swapDetails.length > 0
          text: "Swap on zram stays in RAM. Disk swap writes pages to storage."
          textFormat: Text.PlainText
          color: Qt.darker(root.foreground, 1.55)
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

        // ------------------------------------------------------ processes
        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen
          text: "AVAILABLE TO RECLAIM"
          foreground: root.foreground
        }

        Repeater {
          model: root.processRows

          Item {
            required property var modelData
            width: column.width
            height: Style.font.body * 2.5

            readonly property bool isProtecting: !!(root.keeper
              && root.keeper.pendingProtectKey === modelData.key
              && root.keeper.listVerb === "protect")

            Column {
              anchors.left: parent.left
              anchors.right: protectBtn.visible ? protectBtn.left : reclaimSize.left
              anchors.rightMargin: Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
              spacing: 1

              Text {
                width: parent.width
                text: modelData.label
                textFormat: Text.PlainText
                color: root.foreground
                font.family: Style.font.family
                font.pixelSize: Style.font.bodySmall
                elide: Text.ElideRight
              }

              Text {
                width: parent.width
                text: modelData.subLabel || ("can free " + (modelData.giveLabel || ""))
                textFormat: Text.PlainText
                color: modelData.thrashing
                  ? root.urgentColor
                  : Qt.darker(root.foreground, 1.5)
                font.family: Style.font.family
                font.pixelSize: Style.font.caption
                elide: Text.ElideRight
              }
            }

            Text {
              id: protectBtn
              anchors.right: reclaimSize.left
              anchors.rightMargin: Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
              visible: modelData.action === "protect"
              text: parent.isProtecting ? "Protecting…" : "Protect"
              textFormat: Text.PlainText
              color: parent.isProtecting
                ? Qt.darker(root.accentColor, 1.3) : root.accentColor
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
              MouseArea {
                anchors.fill: parent
                anchors.margins: -Style.space(5)
                cursorShape: Qt.PointingHandCursor
                enabled: root.actionsReady
                  && !(root.keeper && root.keeper.pendingProtectKey !== "")
                onClicked: if (root.keeper) root.keeper.protect(modelData.key)
              }
            }

            Text {
              id: reclaimSize
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              text: Model.formatBytes(modelData.bytes)
              textFormat: Text.PlainText
              color: Qt.darker(root.foreground, 1.3)
              font.family: Style.font.family
              font.pixelSize: Style.font.bodySmall
            }
          }
        }

        Text {
          width: parent.width
          visible: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
            && root.processRows.length === 0
          text: "Nothing above the noise floor for reclaim."
          textFormat: Text.PlainText
          color: Qt.darker(root.foreground, 1.55)
          font.family: Style.font.family
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }

        // ------------------------------------------------- protected list
        PanelSectionHeader {
          width: parent.width
          visible: root.detailsOpen && root.loaded && !Model.isUnknown(root.state)
            && root.protectedRows.length > 0
          text: "NEVER RECLAIMED"
          foreground: root.foreground
        }

        Repeater {
          model: root.protectedRows

          Item {
            required property var modelData
            width: column.width
            height: Style.font.body * 1.8

            readonly property bool isReleasing: !!(root.keeper
              && root.keeper.pendingProtectKey === modelData.key
              && root.keeper.listVerb === "release")

            Text {
              anchors.left: parent.left
              anchors.right: releaseBtn.visible ? releaseBtn.left : sizeText.left
              anchors.rightMargin: Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
              text: modelData.label
              textFormat: Text.PlainText
              color: Qt.darker(root.foreground, 1.5)
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
            }

            Text {
              id: releaseBtn
              anchors.right: sizeText.left
              anchors.rightMargin: Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
              visible: modelData.action === "release"
              text: parent.isReleasing ? "Releasing…" : "Release"
              textFormat: Text.PlainText
              color: parent.isReleasing
                ? Qt.darker(root.accentColor, 1.3) : root.accentColor
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
              MouseArea {
                anchors.fill: parent
                anchors.margins: -Style.space(5)
                cursorShape: Qt.PointingHandCursor
                enabled: root.actionsReady
                  && !(root.keeper && root.keeper.pendingProtectKey !== "")
                onClicked: if (root.keeper) root.keeper.unprotect(modelData.key)
              }
            }

            Text {
              id: sizeText
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              text: Model.formatBytes(modelData.bytes)
              textFormat: Text.PlainText
              color: Qt.darker(root.foreground, 1.65)
              font.family: Style.font.family
              font.pixelSize: Style.font.caption
            }
          }
        }

        // ---------------------------------------------- F3: session impact
        Column {
          width: parent.width
          spacing: Style.space(8)
          visible: root.detailsOpen && root.sessionImpact !== null

          PanelSeparator { width: parent.width; visible: root.detailsOpen; foreground: root.foreground }

          Text {
            width: parent.width
            text: root.sessionImpact ? root.sessionImpact.summary : ""
            textFormat: Text.PlainText
            color: Qt.darker(root.foreground, 1.35)
            font.family: Style.font.family
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
            horizontalAlignment: Text.AlignHCenter
          }
        }

        }
      }
    }
  }
}
