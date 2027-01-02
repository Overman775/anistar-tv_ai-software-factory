import 'package:core/data.dart';
import 'package:dio/dio.dart';
import 'package:html/dom.dart';
import 'package:networking/networking.dart';

import 'anistar_failure.dart';
import 'anistar_favorites_html.dart';
import 'anistar_html_parser.dart';
import 'anistar_search_source.dart';
import 'anistar_session_interceptor.dart';
import 'contract/anistar_anime_details_dto.dart';
import 'contract/anistar_catalog_filter_dto.dart';
import 'contract/anistar_catalog_page_dto.dart';
import 'contract/anistar_catalog_sort.dart';
import 'contract/anistar_episode_dto.dart';
import 'contract/anistar_episode_key.dart';
import 'html_catalog_parameters.dart';
import 'html_decoder.dart';
import 'parsed_episode.dart';

final class AnistarSource {
  static const _detailRedirectStatuses = {301, 302, 303, 307, 308};
  static const _maxDetailRedirects = 3;
  static final _detailSlugPattern = RegExp(r'^(\d+)-[^/\\?#]*$');

  final Uri baseUri;
  final Dio _dio;
  final AnistarSearchSource _search;
  final int Function()? _accessGeneration;
  int? _catalogAccess;
  List<AnistarCatalogFilterDto>? _genreMenu;
  ({Future<Document> response, bool refresh})? _catalogRequest;

  AnistarSource(this._dio, {int Function()? accessGeneration})
    : baseUri = Uri.parse(_dio.options.baseUrl),
      _search = AnistarSearchSource(_dio, accessGeneration),
      _accessGeneration = accessGeneration;

  Future<AnistarCatalogPageDto> search(String query, {int page = 1, RequestCancellation? cancellation}) =>
      _search.search(query, page: page, cancellation: cancellation);

  Future<AnistarCatalogPageDto> catalog(int page, {String? filterPath, AnistarCatalogSort? sort}) async {
    if (page < 1) {
      throw const AnistarFailure(message: 'Некорректный номер страницы.');
    }
    if (filterPath != null && !HtmlCatalogParameters.isValidPath(filterPath)) {
      throw const AnistarFailure(message: 'Некорректный адрес фильтра.');
    }
    final defaultAuthorSort = filterPath?.startsWith('/filter/author/') == true
        ? const AnistarCatalogSort(AnistarSortCriterion.date)
        : null;
    final requestedSort = sort ?? defaultAuthorSort;
    final parameters = requestedSort == null ? null : HtmlCatalogParameters(requestedSort);
    final path = (filterPath ?? '/anime/').substring(1);
    final homePage = page == 1 && path == 'anime/' && parameters == null;
    final access = _accessGeneration?.call();
    final parser = AnistarHtmlParser(baseUri);
    if (homePage) {
      final document = await _catalogHome(access);
      _verifyAccess(access);
      return parser.catalogDocument(document, page, filterPath: filterPath);
    }
    final source = await _html(
      page == 1 ? path : '${path}page/$page/',
      sortCookies: parameters?.cookies(filterPath ?? '/anime/'),
      expectedAccess: access,
    );
    _verifyAccess(access);
    parameters?.verify(source);
    return parser.catalog(source, page, filterPath: filterPath);
  }

  Future<List<AnistarCatalogFilterDto>> genres({bool refresh = false}) async {
    final access = _accessGeneration?.call();
    _syncCatalogAccess(access);
    final menu = _genreMenu;
    if (!refresh && menu != null) return menu;

    final document = await _catalogHome(access, refresh: refresh);
    _verifyAccess(access);
    final filters = AnistarHtmlParser(baseUri).genreMenuDocument(document);
    if (filters.isEmpty) {
      throw const AnistarFailure(message: 'Не удалось загрузить жанры AniStar. Попробуйте снова.');
    }
    return filters;
  }

  void _syncCatalogAccess(int? access) {
    if (_catalogAccess == access) return;
    _catalogAccess = access;
    _genreMenu = null;
    _catalogRequest = null;
  }

  Future<Document> _catalogHome(int? access, {bool refresh = false}) async {
    _syncCatalogAccess(access);
    final pending = _catalogRequest;
    if (pending != null && (!refresh || pending.refresh)) return pending.response;
    if (refresh) _genreMenu = null;
    final response = _html('anime/', expectedAccess: access).then((source) {
      _verifyAccess(access);
      return AnistarHtmlParser(baseUri).parseDocument(source);
    });
    _catalogRequest = (response: response, refresh: refresh);
    try {
      final document = await response;
      if (identical(_catalogRequest?.response, response)) {
        final menu = AnistarHtmlParser(baseUri).genreMenuDocument(document);
        _genreMenu = menu.isEmpty ? null : menu;
      }
      return document;
    } finally {
      if (identical(_catalogRequest?.response, response)) _catalogRequest = null;
    }
  }

  Future<AnistarAnimeDetailsDto> details(String slug) => _details(slug, expectedAccess: _accessGeneration?.call());

  Future<AnistarAnimeDetailsDto> _details(String slug, {int? expectedAccess}) async {
    final idText = _detailSlugPattern.firstMatch(slug)?.group(1);
    final animeId = idText == null ? null : int.tryParse(idText);
    if (animeId == null || animeId <= 0) {
      throw const AnistarFailure(message: 'Некорректный адрес аниме.');
    }
    final parser = AnistarHtmlParser(baseUri);
    final visited = {slug};
    var currentSlug = slug;
    for (var hop = 0; hop <= _maxDetailRedirects; hop++) {
      final response = await _htmlPage('$currentSlug.html', expectedAccess: expectedAccess, allowDetailRedirect: true);
      if (!_detailRedirectStatuses.contains(response.statusCode)) {
        return parser.details(_decodeHtml(response), currentSlug);
      }
      final location = response.headers['location']?.singleOrNull;
      final nextSlug = parser.canonicalDetailSlug(location, animeId);
      if (nextSlug == null || !visited.add(nextSlug)) {
        throw const AnistarFailure(message: 'AniStar вернул неподдерживаемое перенаправление карточки.');
      }
      currentSlug = nextSlug;
    }

    throw const AnistarFailure(message: 'AniStar слишком много раз перенаправил карточку.');
  }

  Future<AnistarCatalogPageDto> favorites(int page) async {
    if (page < 1) {
      throw const AnistarFailure(message: 'Некорректный номер страницы.');
    }
    final access = _accessGeneration?.call();
    final source = await _html('index.php?do=favorites&cstart=$page', expectedAccess: access);
    _verifyAccess(access);

    return AnistarHtmlParser(baseUri).catalog(source, page, favorites: true);
  }

  Future<bool> favoriteStatus({required int animeId, required String slug}) =>
      _favoriteStatus(animeId, slug, _accessGeneration?.call());

  Future<bool> _favoriteStatus(int animeId, String slug, int? expectedAccess) async {
    final detail = await _details(slug, expectedAccess: expectedAccess);
    _verifyAccess(expectedAccess);
    final status = detail.isFavorite;
    if (detail.id != animeId || status == null) {
      throw const AnistarFailure(message: 'Не удалось определить избранное на сайте. Обновите страницу.');
    }

    return status;
  }

  Future<bool> setFavorite({required int animeId, required String slug, required bool favorite}) async {
    if (!RegExp(r'^\d+-[^/?#]*$').hasMatch(slug) || int.tryParse(slug.split('-').first) != animeId) {
      throw const AnistarFailure(message: 'Некорректный адрес аниме.');
    }
    final expectedAccess = _accessGeneration?.call();
    final page = await _html('$slug.html', expectedAccess: expectedAccess);
    _verifyAccess(expectedAccess);
    final current = AnistarFavoritesHtml.fragmentStatus(page, animeId);
    if (current == null) {
      throw const AnistarFailure(message: 'Не удалось определить избранное на сайте. Обновите страницу.');
    }
    if (current == favorite) {
      return current;
    }
    final response = await _dio.get<List<int>>(
      'engine/ajax/favorites.php',
      queryParameters: {
        'fav_id': animeId,
        'action': favorite ? 'plus' : 'minus',
        'skin': AnistarFavoritesHtml.skin(page),
        'alert': 0,
      },
      options: DioClient.withoutRetry(
        Options(
          responseType: ResponseType.bytes,
          extra: {AnistarSessionInterceptor.expectedAccessKey: ?expectedAccess},
          headers: {
            'Accept': 'text/html',
            'User-Agent': 'AniStarTV/1.0',
            'Cache-Control': 'no-cache',
            'Referer': baseUri.resolve('$slug.html').toString(),
            'X-Requested-With': 'XMLHttpRequest',
          },
        ),
      ),
    );
    _verifyAccess(expectedAccess);
    final fragment = HtmlDecoder.decode(response.data ?? const [], response.headers.value('content-type'));
    if (AnistarFavoritesHtml.fragmentStatus(fragment, animeId) != favorite) {
      throw const AnistarFailure(message: 'AniStar не подтвердил изменение избранного. Обновите статус.');
    }
    final confirmed = await _favoriteStatus(animeId, slug, expectedAccess);
    _verifyAccess(expectedAccess);
    if (confirmed != favorite) {
      throw const AnistarFailure(message: 'Избранное на сайте не изменилось. Повторите проверку.');
    }

    return confirmed;
  }

  Future<List<AnistarEpisodeDto>> episodes(int animeId) async {
    final access = _accessGeneration?.call();
    return List.unmodifiable((await _playlist(animeId, access)).map((item) => item.episode));
  }

  Uri playerUri(int animeId) => baseUri.resolve('test/player2/videoas_p2p_new.php?id=$animeId');

  Future<Set<AnistarEpisodeKey>> watchedEpisodes(int animeId) async {
    final access = _accessGeneration?.call();
    return _watched(await _playlist(animeId, access));
  }

  Set<AnistarEpisodeKey> _watched(List<ParsedEpisode> playlist) => Set.unmodifiable(<AnistarEpisodeKey>[
    for (final item in playlist)
      if (item.episode.isWatched) ?item.episode.key,
  ]);

  Future<Set<AnistarEpisodeKey>> markWatched({required int animeId, required AnistarEpisodeKey episodeKey}) async {
    final access = _accessGeneration?.call();
    final playlist = await _playlist(animeId, access);
    _verifyAccess(access);
    final matches = playlist.where((item) => item.episode.key == episodeKey);
    if (matches.length != 1 || !matches.first.episode.isAvailable || matches.first.episode.key == null) {
      throw const AnistarFailure(message: 'Не удалось найти серию для отметки просмотра.');
    }
    final episode = matches.first;
    if (episode.episode.isWatched) {
      return _watched(playlist);
    }
    final mediaId = episode.mediaId;
    if (mediaId == null) {
      throw const AnistarFailure(message: 'AniStar не выдал идентификатор просмотра серии.');
    }
    _verifyAccess(access);
    await _dio.get<List<int>>(
      'engine/ajax/ns.php',
      queryParameters: {'vid': mediaId},
      options: DioClient.withoutRetry(
        Options(
          responseType: ResponseType.bytes,
          extra: {AnistarSessionInterceptor.expectedAccessKey: ?access},
          headers: {
            'Referer': playerUri(animeId).toString(),
            'Cache-Control': 'no-cache',
            'User-Agent': 'AniStarTV/1.0',
          },
        ),
      ),
    );
    _verifyAccess(access);
    final confirmed = _watched(await _playlist(animeId, access));
    _verifyAccess(access);
    if (!confirmed.contains(episodeKey)) {
      throw const AnistarFailure(message: 'AniStar не подтвердил отметку просмотра.');
    }

    return confirmed;
  }

  Future<List<ParsedEpisode>> _playlist(int animeId, int? access) async {
    if (animeId <= 0) {
      throw const AnistarFailure(message: 'Некорректный номер аниме.');
    }
    final source = await _html('test/player2/videoas_p2p_new.php?id=$animeId', expectedAccess: access);
    _verifyAccess(access);

    return AnistarHtmlParser(baseUri)
        .parsedEpisodes(source, animeId: animeId, httpHeaders: {'Referer': playerUri(animeId).toString()});
  }

  void _verifyAccess(int? expectedAccess) {
    if (expectedAccess != null && expectedAccess != _accessGeneration?.call()) {
      throw const AnistarFailure(message: 'Запрос относится к завершённой сессии.');
    }
  }

  Future<String> _html(String path, {Map<String, String>? sortCookies, int? expectedAccess}) async =>
      _decodeHtml(await _htmlPage(path, sortCookies: sortCookies, expectedAccess: expectedAccess));

  Future<Response<List<int>>> _htmlPage(
    String path, {
    Map<String, String>? sortCookies,
    int? expectedAccess,
    bool allowDetailRedirect = false,
  }) async {
    _verifyAccess(expectedAccess);
    final Response<List<int>> response;
    try {
      response = await _dio.get<List<int>>(
        path,
        options: Options(
          responseType: ResponseType.bytes,
          followRedirects: allowDetailRedirect ? false : null,
          validateStatus: allowDetailRedirect ? _validateDetailStatus : null,
          extra: {'anistarSortCookies': ?sortCookies, AnistarSessionInterceptor.expectedAccessKey: ?expectedAccess},
          headers: {
            'Accept': 'text/html',
            'User-Agent': 'AniStarTV/1.0',
            'Cache-Control': 'no-cache',
            if (sortCookies != null)
              'Cookie': sortCookies.entries.map((entry) => '${entry.key}=${entry.value}').join('; '),
          },
        ),
      );
    } on DioException catch (error, stackTrace) {
      final failure = error.error;
      if (failure is AnistarFailure) {
        Error.throwWithStackTrace(failure, stackTrace);
      }
      if (error.response?.statusCode != 403 && error.response?.headers.value('cf-mitigated') != 'challenge') {
        rethrow;
      }
      Error.throwWithStackTrace(
        const AnistarFailure(
          message: 'AniStar отклонил запрос или требует проверку браузера. Попробуйте другое зеркало.',
        ),
        stackTrace,
      );
    }
    _verifyAccess(expectedAccess);
    if (response.headers.value('cf-mitigated') == 'challenge') {
      throw const AnistarFailure(message: 'AniStar запросил проверку браузера. Попробуйте другое зеркало.');
    }

    return response;
  }

  static bool _validateDetailStatus(int? status) =>
      status != null && ((status >= 200 && status < 300) || _detailRedirectStatuses.contains(status));

  static String _decodeHtml(Response<List<int>> response) {
    final data = response.data;
    if (data == null) {
      throw const AnistarFailure(message: 'AniStar вернул пустую страницу.');
    }

    return HtmlDecoder.decode(data, response.headers.value('content-type'));
  }
}
