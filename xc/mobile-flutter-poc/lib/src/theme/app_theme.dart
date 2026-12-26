import 'package:flutter/cupertino.dart' show CupertinoPageTransitionsBuilder;
import 'package:flutter/material.dart';

import 'design_tokens.generated.dart';

class AppTheme {
  static const brand = DesignTokens.semanticLightPrimary;
  static const brandContainer = DesignTokens.colorsBrandPrimaryContainer;
  static const brandGradientEnd = DesignTokens.colorsBrandGradientEnd;
  static const danger = DesignTokens.colorsStatusDanger;
  static const success = DesignTokens.colorsStatusSuccess;
  static const warning = DesignTokens.colorsStatusWarning;
  static const weChatOnline = DesignTokens.colorsStatusSuccess;
  static const momentAccent = DesignTokens.colorsMomentAccentLight;
  static const momentChipBg = DesignTokens.colorsMomentChipBgLight;
  static const replyBoxBg = DesignTokens.colorsMomentReplyBgLight;
  static const page = DesignTokens.semanticLightPage;
  static const surface = DesignTokens.semanticLightSurface;
  static const surfaceHigh = DesignTokens.semanticLightSurfaceHigh;
  static const divider = DesignTokens.semanticLightBorder;
  static const textPrimary = DesignTokens.semanticLightTextPrimary;
  static const textSecondary = DesignTokens.semanticLightTextSecondary;
  static const textStrongSecondary = DesignTokens.colorsNeutralLightN600;
  static const textTertiary = DesignTokens.colorsNeutralLightN500;

  static Duration motionDuration(BuildContext context,
          {int milliseconds = DesignTokens.motionStandardMs}) =>
      MediaQuery.disableAnimationsOf(context) ||
              MediaQuery.accessibleNavigationOf(context)
          ? const Duration(milliseconds: DesignTokens.motionReducedMs)
          : Duration(milliseconds: milliseconds);

  static XcagiThemeColors colors(BuildContext context) {
    final extension = Theme.of(context).extension<XcagiThemeColors>();
    if (extension != null) return extension;
    return Theme.of(context).brightness == Brightness.dark
        ? XcagiThemeColors.dark
        : XcagiThemeColors.light;
  }

  static ThemeData light() => _theme(Brightness.light);
  static ThemeData dark() => _theme(Brightness.dark);

  static ThemeData _theme(Brightness brightness) {
    final night = brightness == Brightness.dark;
    final palette = night ? XcagiThemeColors.dark : XcagiThemeColors.light;
    final overlay = night ? const Color(0xFF2B2E35) : const Color(0xFF1F2329);
    final overlayText = night ? palette.textPrimary : Colors.white;
    final scheme = ColorScheme.fromSeed(
      seedColor: palette.brand,
      brightness: brightness,
    ).copyWith(
      primary: palette.brand,
      onPrimary: night ? DesignTokens.colorsNeutralLightN900 : palette.surface,
      primaryContainer: palette.brandContainer,
      onPrimaryContainer: night ? DesignTokens.mobileColorsDarkOnBrandContainer : DesignTokens.mobileColorsLightOnBrandContainer,
      secondary: success,
      onSecondary: DesignTokens.colorsNeutralLightN900,
      secondaryContainer: night ? DesignTokens.mobileColorsDarkSuccessContainer : DesignTokens.colorsStatusSuccessContainer,
      onSecondaryContainer: night ? DesignTokens.colorsStatusSuccessLight : DesignTokens.mobileColorsLightOnSuccessContainer,
      tertiary: palette.brand,
      surfaceTint: palette.brand,
      surface: palette.surface,
      onSurface: palette.textPrimary,
      surfaceContainerHighest: palette.surfaceHigh,
      onSurfaceVariant: palette.textSecondary,
      outline: night ? palette.divider : palette.textSecondary,
      outlineVariant: night ? palette.surfaceHigh : palette.divider,
      error: danger,
      onError: DesignTokens.colorsNeutralLightN900,
      errorContainer: night ? DesignTokens.mobileColorsDarkErrorContainer : DesignTokens.mobileColorsLightErrorContainer,
      onErrorContainer: night ? DesignTokens.mobileColorsDarkOnErrorContainer : DesignTokens.mobileColorsLightOnErrorContainer,
    );

    return ThemeData(
      useMaterial3: true,
      brightness: brightness,
      colorScheme: scheme,
      focusColor: palette.brand.withValues(alpha: DesignTokens.focusRingAlpha),
      extensions: [palette],
      scaffoldBackgroundColor: palette.page,
      appBarTheme: AppBarTheme(
        backgroundColor: palette.surface,
        foregroundColor: palette.textPrimary,
        surfaceTintColor: Colors.transparent,
        scrolledUnderElevation: DesignTokens.elevationNone,
        elevation: DesignTokens.elevationNone,
        centerTitle: false,
      ),
      navigationBarTheme: NavigationBarThemeData(
        backgroundColor: palette.surface,
        indicatorColor: night ? palette.surfaceHigh : palette.brandContainer,
        height: DesignTokens.mobileGeometryNavigationHeight,
        iconTheme: WidgetStateProperty.resolveWith(
          (states) => IconThemeData(
            size: DesignTokens.mobileGeometryNavigationIcon,
            color:
                states.contains(WidgetState.selected) ? palette.brand : palette.textSecondary,
          ),
        ),
        labelTextStyle: WidgetStateProperty.resolveWith(
          (states) => TextStyle(
            fontSize: DesignTokens.mobileGeometryNavigationLabel,
            fontWeight: states.contains(WidgetState.selected)
                ? DesignTokens.typographyDisplayLargeWeight
                : DesignTokens.typographyLabelLargeWeight,
            color:
                states.contains(WidgetState.selected) ? palette.brand : palette.textSecondary,
          ),
        ),
      ),
      dividerTheme: DividerThemeData(
        color: palette.divider,
        thickness: DesignTokens.mobileGeometryDividerThickness,
        space: 0,
      ),
      cardTheme: _cardTheme(palette.surface, palette.divider),
      dialogTheme: _dialogTheme(palette.surface),
      bottomSheetTheme: _bottomSheetTheme(palette.surface, palette.divider),
      popupMenuTheme: _popupMenuTheme(palette.surface),
      sliderTheme: _sliderTheme(palette.brand, palette.divider),
      filledButtonTheme: _filledButtonTheme(),
      outlinedButtonTheme: _outlinedButtons,
      progressIndicatorTheme: const ProgressIndicatorThemeData(strokeWidth: 2.5),
      inputDecorationTheme: _inputDecorationTheme,
      snackBarTheme: _snackBarTheme(
        background: overlay,
        foreground: overlayText,
        actionColor: DesignTokens.colorsBrandPrimaryLight,
      ),
      textSelectionTheme: _textSelectionTheme(palette.brand),
      tooltipTheme: _tooltipTheme(
        background: overlay,
        foreground: overlayText,
      ),
      pageTransitionsTheme: _pageTransitionsTheme,
      textTheme: _typography(palette.textPrimary),
    );
  }

  // Use native Material overlays and their built-in focus, modal barrier, layer
  // and keyboard behavior. Geometry and motion values come from DesignTokens.
  static DialogThemeData _dialogTheme(Color color) => DialogThemeData(
        backgroundColor: color,
        surfaceTintColor: Colors.transparent,
        elevation: DesignTokens.elevationLevel2,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(DesignTokens.radiusLarge),
        ),
      );

  static BottomSheetThemeData _bottomSheetTheme(Color color, Color divider) =>
      BottomSheetThemeData(
        backgroundColor: color,
        modalBackgroundColor: color,
        surfaceTintColor: Colors.transparent,
        elevation: DesignTokens.elevationLevel2,
        modalElevation: DesignTokens.elevationLevel3,
        showDragHandle: true,
        dragHandleColor: divider,
        shape: const RoundedRectangleBorder(
          borderRadius: BorderRadius.vertical(
            top: Radius.circular(DesignTokens.radiusLarge),
          ),
        ),
      );

  static PopupMenuThemeData _popupMenuTheme(Color color) =>
      PopupMenuThemeData(
        color: color,
        surfaceTintColor: Colors.transparent,
        elevation: DesignTokens.elevationLevel2,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(DesignTokens.radiusMedium),
        ),
      );

  static SliderThemeData _sliderTheme(Color primary, Color divider) =>
      SliderThemeData(
        trackHeight: DesignTokens.spacingXs,
        activeTrackColor: primary,
        inactiveTrackColor: divider,
        thumbColor: primary,
      );

  // Native Material components keep the same geometry in both themes.
  static CardThemeData _cardTheme(Color color, Color border) => CardThemeData(
        color: color,
        surfaceTintColor: Colors.transparent,
        elevation: DesignTokens.componentsCardElevation,
        margin: EdgeInsets.zero,
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(DesignTokens.componentsCardRadius),
          side: BorderSide(color: border, width: 0.5),
        ),
      );

  static final _buttonShape = RoundedRectangleBorder(
    borderRadius: BorderRadius.circular(DesignTokens.mobileGeometryButtonRadius),
  );
  static const _buttonSize = Size(0, DesignTokens.mobileGeometryButtonMinHeight);
  static final _outlinedButtons = OutlinedButtonThemeData(style: OutlinedButton.styleFrom(
    minimumSize: _buttonSize, shape: _buttonShape,
  ));

  static FilledButtonThemeData _filledButtonTheme() => FilledButtonThemeData(
        style: FilledButton.styleFrom(
          backgroundColor: brand,
          foregroundColor: surface,
          minimumSize: _buttonSize,
          elevation: DesignTokens.elevationNone,
          shape: _buttonShape,
          textStyle: const TextStyle(
            fontSize: DesignTokens.componentsButtonLabelSize,
            fontWeight: DesignTokens.componentsButtonWeight,
          ),
        ),
      );

  static const _inputDecorationTheme = InputDecorationTheme(
    border: InputBorder.none,
    filled: false,
    contentPadding: EdgeInsets.symmetric(
      horizontal: DesignTokens.mobileGeometryInputPaddingX,
      vertical: DesignTokens.componentsInputPaddingY,
    ),
  );

  static SnackBarThemeData _snackBarTheme({
    required Color background,
    required Color foreground,
    required Color actionColor,
  }) =>
      SnackBarThemeData(
        behavior: SnackBarBehavior.floating,
        backgroundColor: background,
        contentTextStyle: TextStyle(
          color: foreground,
          fontSize: DesignTokens.typographyBodyMediumSize,
          height: DesignTokens.typographyBodyMediumLineHeight /
              DesignTokens.typographyBodyMediumSize,
          fontWeight: FontWeight.w400,
          letterSpacing: 0,
        ),
        actionTextColor: actionColor,
        elevation: DesignTokens.elevationLevel2,
        insetPadding: const EdgeInsets.fromLTRB(16, 0, 16, 12),
        shape: RoundedRectangleBorder(
          borderRadius: BorderRadius.circular(DesignTokens.radiusMedium),
        ),
      );

  static TextSelectionThemeData _textSelectionTheme(Color primary) =>
      TextSelectionThemeData(
        cursorColor: primary,
        selectionColor: primary.withValues(alpha: 0.22),
        selectionHandleColor: primary,
      );

  static TooltipThemeData _tooltipTheme({
    required Color background,
    required Color foreground,
  }) =>
      TooltipThemeData(
        waitDuration: const Duration(milliseconds: 500),
        preferBelow: true,
        padding: const EdgeInsets.symmetric(horizontal: 10, vertical: 6),
        decoration: BoxDecoration(
          color: background.withValues(alpha: 0.94),
          borderRadius: BorderRadius.circular(DesignTokens.radiusSmall),
        ),
        textStyle: TextStyle(
          color: foreground,
          fontSize: DesignTokens.typographyLabelMediumSize,
          height: 1.3,
          fontWeight: FontWeight.w500,
          letterSpacing: 0,
        ),
      );

  static const _pageTransitionsTheme = PageTransitionsTheme(
    builders: {
      TargetPlatform.android: FadeForwardsPageTransitionsBuilder(),
      TargetPlatform.fuchsia: FadeForwardsPageTransitionsBuilder(),
      TargetPlatform.iOS: CupertinoPageTransitionsBuilder(),
      TargetPlatform.macOS: CupertinoPageTransitionsBuilder(),
      TargetPlatform.linux: FadeForwardsPageTransitionsBuilder(),
      TargetPlatform.windows: FadeForwardsPageTransitionsBuilder(),
    },
  );

  static TextTheme _typography(Color color) {
    TextStyle style(double fontSize, FontWeight fontWeight, double lineHeight) {
      return TextStyle(
        fontSize: fontSize,
        fontWeight: fontWeight,
        color: color,
        height: lineHeight / fontSize,
        letterSpacing: 0,
      );
    }

    return TextTheme(
      displayLarge: style(DesignTokens.typographyDisplayLargeSize, DesignTokens.typographyDisplayLargeWeight, DesignTokens.typographyDisplayLargeLineHeight),
      displayMedium: style(DesignTokens.typographyDisplayMediumSize, DesignTokens.typographyDisplayMediumWeight, DesignTokens.typographyDisplayMediumLineHeight),
      displaySmall: style(DesignTokens.typographyDisplaySmallSize, DesignTokens.typographyDisplaySmallWeight, DesignTokens.typographyDisplaySmallLineHeight),
      headlineLarge: style(DesignTokens.typographyHeadlineLargeSize, DesignTokens.typographyHeadlineLargeWeight, DesignTokens.typographyHeadlineLargeLineHeight),
      headlineMedium: style(DesignTokens.typographyHeadlineMediumSize, DesignTokens.typographyHeadlineMediumWeight, DesignTokens.typographyHeadlineMediumLineHeight),
      headlineSmall: style(DesignTokens.typographyHeadlineSmallSize, DesignTokens.typographyHeadlineSmallWeight, DesignTokens.typographyHeadlineSmallLineHeight),
      titleLarge: style(DesignTokens.typographyTitleLargeSize, DesignTokens.typographyTitleLargeWeight, DesignTokens.typographyTitleLargeLineHeight),
      titleMedium: style(DesignTokens.typographyTitleMediumSize, DesignTokens.typographyTitleMediumWeight, DesignTokens.typographyTitleMediumLineHeight),
      titleSmall: style(DesignTokens.typographyTitleSmallSize, DesignTokens.typographyTitleSmallWeight, DesignTokens.typographyTitleSmallLineHeight),
      bodyLarge: style(DesignTokens.typographyBodyLargeSize, DesignTokens.typographyBodyLargeWeight, DesignTokens.typographyBodyLargeLineHeight),
      bodyMedium: style(DesignTokens.typographyBodyMediumSize, DesignTokens.typographyBodyMediumWeight, DesignTokens.typographyBodyMediumLineHeight),
      bodySmall: style(DesignTokens.typographyBodySmallSize, DesignTokens.typographyBodySmallWeight, DesignTokens.typographyBodySmallLineHeight),
      labelLarge: style(DesignTokens.typographyLabelLargeSize, DesignTokens.typographyLabelLargeWeight, DesignTokens.typographyLabelLargeLineHeight),
      labelMedium: style(DesignTokens.typographyLabelMediumSize, DesignTokens.typographyLabelMediumWeight, DesignTokens.typographyLabelMediumLineHeight),
      labelSmall: style(DesignTokens.typographyLabelSmallSize, DesignTokens.typographyLabelSmallWeight, DesignTokens.typographyLabelSmallLineHeight),
    );
  }
}

class XcagiShapeTokens {
  const XcagiShapeTokens._();

  static const extraSmall = DesignTokens.radiusExtraSmall;
  static const small = DesignTokens.radiusSmall;
  static const medium = DesignTokens.radiusMedium;
  static const large = DesignTokens.radiusLarge;
  static const extraLarge = DesignTokens.radiusExtraLarge;
}

class XcagiElevation {
  const XcagiElevation._();

  static const none = DesignTokens.elevationNone;
  static const level1 = DesignTokens.elevationLevel1;
  static const level2 = DesignTokens.elevationLevel2;
  static const level3 = DesignTokens.elevationLevel3;
}

class XcagiSpacing {
  const XcagiSpacing._();

  static const xs = DesignTokens.spacingXs;
  static const sm = DesignTokens.spacingSm;
  static const md = DesignTokens.spacingMd;
  static const lg = DesignTokens.spacingLg;
  static const xl = DesignTokens.spacingXl;
  static const xxl = DesignTokens.spacingXxl;
  static const xxxl = DesignTokens.spacingXxxl;
}

class XcagiThemeColors extends ThemeExtension<XcagiThemeColors> {
  const XcagiThemeColors({
    required this.brand,
    required this.brandContainer,
    required this.brandGradientEnd,
    required this.danger,
    required this.success,
    required this.warning,
    required this.weChatGreen,
    required this.weChatOnline,
    required this.weChatInputBg,
    required this.weChatDivider,
    required this.chatUserBubble,
    required this.chatUserBubbleText,
    required this.momentAccent,
    required this.momentChipBg,
    required this.replyBoxBg,
    required this.page,
    required this.surface,
    required this.surfaceHigh,
    required this.divider,
    required this.textPrimary,
    required this.textSecondary,
    required this.textStrongSecondary,
    required this.textTertiary,
  });

  static const light = XcagiThemeColors(
    brand: AppTheme.brand,
    brandContainer: AppTheme.brandContainer,
    brandGradientEnd: AppTheme.brandGradientEnd,
    danger: AppTheme.danger,
    success: AppTheme.success,
    warning: AppTheme.warning,
    weChatGreen: DesignTokens.mobileColorsWechatGreenLight,
    weChatOnline: AppTheme.weChatOnline,
    weChatInputBg: AppTheme.page,
    weChatDivider: AppTheme.divider,
    chatUserBubble: AppTheme.brand,
    chatUserBubbleText: AppTheme.surface,
    momentAccent: AppTheme.momentAccent,
    momentChipBg: AppTheme.momentChipBg,
    replyBoxBg: AppTheme.replyBoxBg,
    page: AppTheme.page,
    surface: AppTheme.surface,
    surfaceHigh: AppTheme.surfaceHigh,
    divider: AppTheme.divider,
    textPrimary: AppTheme.textPrimary,
    textSecondary: AppTheme.textSecondary,
    textStrongSecondary: AppTheme.textStrongSecondary,
    textTertiary: AppTheme.textTertiary,
  );

  static const dark = XcagiThemeColors(
    brand: DesignTokens.colorsBrandPrimaryLight,
    brandContainer: DesignTokens.mobileColorsDarkBrandContainer,
    brandGradientEnd: DesignTokens.mobileColorsDarkBrandGradientEnd,
    danger: AppTheme.danger,
    success: DesignTokens.colorsStatusSuccessLight,
    warning: AppTheme.warning,
    weChatGreen: DesignTokens.mobileColorsWechatGreenDark,
    weChatOnline: DesignTokens.colorsStatusSuccessLight,
    weChatInputBg: DesignTokens.colorsNeutralDarkSurfaceVariant,
    weChatDivider: DesignTokens.colorsNeutralDarkBorder,
    chatUserBubble: DesignTokens.colorsBrandPrimaryDark,
    chatUserBubbleText: DesignTokens.colorsChatUserTextDark,
    momentAccent: DesignTokens.colorsMomentAccentDark,
    momentChipBg: DesignTokens.colorsMomentChipBgDark,
    replyBoxBg: DesignTokens.colorsMomentReplyBgDark,
    page: DesignTokens.mobileColorsDarkPage,
    surface: DesignTokens.mobileColorsDarkSurface,
    surfaceHigh: DesignTokens.mobileColorsDarkSurfaceHigh,
    divider: DesignTokens.mobileColorsDarkDivider,
    textPrimary: DesignTokens.mobileColorsDarkTextPrimary,
    textSecondary: DesignTokens.mobileColorsDarkTextSecondary,
    textStrongSecondary: DesignTokens.mobileColorsDarkTextStrongSecondary,
    textTertiary: DesignTokens.mobileColorsDarkTextTertiary,
  );

  final Color brand;
  final Color brandContainer;
  final Color brandGradientEnd;
  final Color danger;
  final Color success;
  final Color warning;
  final Color weChatGreen;
  final Color weChatOnline;
  final Color weChatInputBg;
  final Color weChatDivider;
  final Color chatUserBubble;
  final Color chatUserBubbleText;
  final Color momentAccent;
  final Color momentChipBg;
  final Color replyBoxBg;
  final Color page;
  final Color surface;
  final Color surfaceHigh;
  final Color divider;
  final Color textPrimary;
  final Color textSecondary;
  final Color textStrongSecondary;
  final Color textTertiary;

  @override
  XcagiThemeColors copyWith({
    Color? brand,
    Color? brandContainer,
    Color? brandGradientEnd,
    Color? danger,
    Color? success,
    Color? warning,
    Color? weChatGreen,
    Color? weChatOnline,
    Color? weChatInputBg,
    Color? weChatDivider,
    Color? chatUserBubble,
    Color? chatUserBubbleText,
    Color? momentAccent,
    Color? momentChipBg,
    Color? replyBoxBg,
    Color? page,
    Color? surface,
    Color? surfaceHigh,
    Color? divider,
    Color? textPrimary,
    Color? textSecondary,
    Color? textStrongSecondary,
    Color? textTertiary,
  }) {
    return XcagiThemeColors(
      brand: brand ?? this.brand,
      brandContainer: brandContainer ?? this.brandContainer,
      brandGradientEnd: brandGradientEnd ?? this.brandGradientEnd,
      danger: danger ?? this.danger,
      success: success ?? this.success,
      warning: warning ?? this.warning,
      weChatGreen: weChatGreen ?? this.weChatGreen,
      weChatOnline: weChatOnline ?? this.weChatOnline,
      weChatInputBg: weChatInputBg ?? this.weChatInputBg,
      weChatDivider: weChatDivider ?? this.weChatDivider,
      chatUserBubble: chatUserBubble ?? this.chatUserBubble,
      chatUserBubbleText: chatUserBubbleText ?? this.chatUserBubbleText,
      momentAccent: momentAccent ?? this.momentAccent,
      momentChipBg: momentChipBg ?? this.momentChipBg,
      replyBoxBg: replyBoxBg ?? this.replyBoxBg,
      page: page ?? this.page,
      surface: surface ?? this.surface,
      surfaceHigh: surfaceHigh ?? this.surfaceHigh,
      divider: divider ?? this.divider,
      textPrimary: textPrimary ?? this.textPrimary,
      textSecondary: textSecondary ?? this.textSecondary,
      textStrongSecondary: textStrongSecondary ?? this.textStrongSecondary,
      textTertiary: textTertiary ?? this.textTertiary,
    );
  }

  @override
  XcagiThemeColors lerp(ThemeExtension<XcagiThemeColors>? other, double t) {
    if (other is! XcagiThemeColors) return this;
    return XcagiThemeColors(
      brand: Color.lerp(brand, other.brand, t)!,
      brandContainer: Color.lerp(brandContainer, other.brandContainer, t)!,
      brandGradientEnd: Color.lerp(
        brandGradientEnd,
        other.brandGradientEnd,
        t,
      )!,
      danger: Color.lerp(danger, other.danger, t)!,
      success: Color.lerp(success, other.success, t)!,
      warning: Color.lerp(warning, other.warning, t)!,
      weChatGreen: Color.lerp(weChatGreen, other.weChatGreen, t)!,
      weChatOnline: Color.lerp(weChatOnline, other.weChatOnline, t)!,
      weChatInputBg: Color.lerp(weChatInputBg, other.weChatInputBg, t)!,
      weChatDivider: Color.lerp(weChatDivider, other.weChatDivider, t)!,
      chatUserBubble: Color.lerp(chatUserBubble, other.chatUserBubble, t)!,
      chatUserBubbleText: Color.lerp(
        chatUserBubbleText,
        other.chatUserBubbleText,
        t,
      )!,
      momentAccent: Color.lerp(momentAccent, other.momentAccent, t)!,
      momentChipBg: Color.lerp(momentChipBg, other.momentChipBg, t)!,
      replyBoxBg: Color.lerp(replyBoxBg, other.replyBoxBg, t)!,
      page: Color.lerp(page, other.page, t)!,
      surface: Color.lerp(surface, other.surface, t)!,
      surfaceHigh: Color.lerp(surfaceHigh, other.surfaceHigh, t)!,
      divider: Color.lerp(divider, other.divider, t)!,
      textPrimary: Color.lerp(textPrimary, other.textPrimary, t)!,
      textSecondary: Color.lerp(textSecondary, other.textSecondary, t)!,
      textStrongSecondary: Color.lerp(
        textStrongSecondary,
        other.textStrongSecondary,
        t,
      )!,
      textTertiary: Color.lerp(textTertiary, other.textTertiary, t)!,
    );
  }
}
