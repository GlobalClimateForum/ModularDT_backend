from django.shortcuts import render
from .serialize import serialize_slide, serialize_section, serialize_parameters, serialize_parameters_json, thumbnail_fields
from django.shortcuts import render
from django.http import HttpResponse
from django.views import View
from django.utils import timezone
from django.http import JsonResponse, StreamingHttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_exempt
from django.core.files.storage import default_storage
from django.views.decorators.http import require_POST
from django.forms.models import model_to_dict
from django.db.models import Prefetch
from django.db import transaction
from django.core.exceptions import ValidationError
from django.utils.dateparse import parse_datetime
from channels.layers import get_channel_layer
from asgiref.sync import async_to_sync
import json
from dtbackend import settings
from uuid import uuid4
from datetime import timedelta
from pathlib import PurePosixPath

from .models import *
from PIL import Image

# -- Config -- 
MAX_THUMB_BYTES = 2 * 1024 * 1024 # Maximum thumbnail size in bytes (2 MB)
MAX_THUMB_SIDE = 4000 # Maximum thumbnail side length in pixels (width or height)
THUMB_FORMATS = {'WEBP': 'webp', 'PNG': 'png'} # Supported thumbnail formats

MAX_IMAGE_BYTES = 10 * 1024 * 1024 # Maximum image size in bytes (10 MB)
IMAGE_FORMATS = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'} # Supported image formats
IMAGE_FOLDER = 'section_images' # Folder for section images in MEDIA_ROOT

# -- 0. Helper Functions --
def build_parameters(pset, s_params):
    params = []
    for p_name, p_data in (s_params or {}).items():
        p_type = p_data.get('type', 'string')
        p_default = p_data.get('default')
        if p_default is None:
            p_default = "" if p_type in ['string', 'select'] else False if p_type == 'boolean' else 0
        params.append(Parameter(
            parameter_set=pset,
            name=p_name,
            description=p_data.get('description', ''),
            ptype=p_type,
            minimum=p_data.get('minimum'),
            maximum=p_data.get('maximum'),
            default=p_default,
            options=p_data.get('options', []),
        ))
    return params

def section_fields(section_data):
    return dict(
        view_type=section_data.get('view_type'),
        content=section_data.get('content'),
        content_path=section_data.get('content_path'),
        width_fraction=section_data.get('width_fraction', 1.0),
        mode=section_data.get('mode', ''),
        url_pattern=section_data.get('url_pattern', ''),
        properties=section_data.get('properties', {}),
    )

# JsonResponse sends milliseconds; the DB stores microseconds. Compare at ms    
def _to_ms(dt):
    return dt.replace(microsecond=dt.microsecond // 1000 * 1000)

# Clear unused Section images
def delete_unused_images(max_age=timedelta(days=7)):
    
    paths = SlideSection.objects.values_list('content_path', flat=True)
    
    used = {p.rsplit('/', 1)[-1] for p in paths if p}
    cutoff = timezone.now() - max_age

    for filename in default_storage.listdir(IMAGE_FOLDER)[1]:
        name = f'{IMAGE_FOLDER}/{filename}'
        if filename not in used and default_storage.get_modified_time(name) < cutoff:
            default_storage.delete(name)
    
# -- 1. Presentation & LivePresentation --
@method_decorator(csrf_exempt, name='dispatch')
class PresentationView(View): 
    
    def get(self, request):
        # Wir prefetchen die Zwischentabelle (sortiert nach Position) 
        # und holen direkt die A-Objekte samt ihren Sections mit.
        prefetch_through = Prefetch(
            'sceneinpresentationposition_set',  # Django-Standardname für die Rückbeziehung der Zwischentabelle
            queryset=SceneInPresentationPosition.objects.select_related('scene')
        )
        
        presentations = Presentation.objects.prefetch_related(prefetch_through).all()

        presentation_list = []
        for presentation in presentations:
            
            scene_list = []
            for line in presentation.sceneinpresentationposition_set.all():
                scene = line.scene  
                      
                scene_list.append({
                    "id": scene.id,
                    "name": scene.name,
                    "created_at": scene.created_at,
                    "updated_at": scene.updated_at,
                    "tags": scene.tag_list,  
                    "position": line.position 
                })

            presentation_list.append({
                "id": presentation.id,
                "name": presentation.name,
                "description": presentation.description,
                "updated_at": presentation.updated_at,
                "created_at": presentation.created_at,
                "scenes": scene_list 
            })

        return JsonResponse({"presentations": presentation_list}, safe=False)


    def post(self, request, *args, **kwargs):
        try: 
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        
        # expected JSON-Format for "as" im POST-Request:
        # "as": [{"id": 1, "position": 1}, {"id": 2, "position": 3}, {"id": 2, "position": 4}]
        presentation_data_list = data.get("as", [])
        
        presentation = Presentation.objects.create(
            name=data.get('name', 'Untitled Presentation'),
            description=data.get('description', '')
        )

        for item in presentation_data_list:
            scene_id = item.get("id")
            position = item.get("position")
            
            if scene_id is not None and position is not None:
                try:
                    scene = Scene.objects.get(id=scene_id)
                    SceneInPresentationPosition.objects.create(
                        presentation=presentation, 
                        scene=scene, 
                        position=position
                    )
                except Scene.DoesNotExist:
                    return JsonResponse({'error': f'Scene with id {scene_id} does not exist'}, status=400)

        return JsonResponse({"message": f"Presentation '{presentation.name}' created successfully.", "presentation_id": presentation.id})

@method_decorator(csrf_exempt, name='dispatch')    
class PresentationDetailView(View):
            
    def get(self, request, presentation_id):
        try:
            presentation = Presentation.objects.prefetch_related('scenes').get(id=presentation_id)
            
            return JsonResponse({
                'id': presentation.id,
                'name': presentation.name,
                'description': presentation.description,
                'created_at': presentation.created_at,
                'updated_at': presentation.updated_at,
                'scenes': [{
                    'id': scene.id,
                    'name': scene.name,
                    'description': scene.description
                } for scene in presentation.scenes.all()]
            })
        except Presentation.DoesNotExist:
            return JsonResponse({'error': 'Presentation not found', 'status': 'error'}, status=404)

    def patch(self, request, presentation_id):
        return self._update(request, presentation_id)
        
    def put(self, request, presentation_id):
        return self._update(request, presentation_id)

    def _update(self, request, presentation_id):
        try:
            presentation = Presentation.objects.get(id=presentation_id)
        except Presentation.DoesNotExist:
            return JsonResponse({'error': 'Presentation not found', 'status': 'error'}, status=404)

        try:
            # JSON-Daten aus dem Vue-Frontend auslesen
            data = json.loads(request.body)
            scenes_data = data.get('scenes', []) # Erwartet: [{"scene_id": "...", "position": 0}, ...]
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON data', 'status': 'error'}, status=400)

        with transaction.atomic():
            # delete old positions
            SceneInPresentationPosition.objects.filter(presentation=presentation).delete()

            # new positions
            new_positions = []
            for item in scenes_data:
                scene_id = item.get('scene_id')
                position = item.get('position')

                if scene_id is None or position is None:
                    return JsonResponse({'error': 'Missing scene_id or position', 'status': 'error'}, status=400)

                try:
                    scene = Scene.objects.get(id=scene_id)
                    new_positions.append(
                        SceneInPresentationPosition(
                            presentation=presentation,
                            scene=scene,
                            position=position
                        )
                    )
                except Scene.DoesNotExist:
                    # Automatischer Rollback durch transaction.atomic()
                    return JsonResponse({'error': f'Scene with ID {scene_id} not found', 'status': 'error'}, status=400)

            # Bulk-insert forr max performance
            SceneInPresentationPosition.objects.bulk_create(new_positions)

        # 4. Erfolgsantwort: Wir geben direkt das aktualisierte Objekt (wie im GET) zurück
        # Dazu holen wir die Präsentation frisch mit den neuen Verknüpfungen aus der DB
        updated_presentation = Presentation.objects.prefetch_related('scenes').get(id=presentation_id)
        updated_presentation.save()
        
        return JsonResponse({
            'status': 'success',
            'message': 'Order updated successfully',
            'presentation': {
                'id': updated_presentation.id,
                'name': updated_presentation.name,
                'description': updated_presentation.description,
                'created_at': updated_presentation.created_at,
                'updated_at': updated_presentation.updated_at,
                'scenes': [{
                    'id': scene.id,
                    'name': scene.name,
                    'description': scene.description
                } for scene in updated_presentation.scenes.all()]
            }
        }, status=200)
    
    def delete(self, request, presentation_id):
        try:
            presentation = Presentation.objects.get(id=presentation_id)
            presentation.delete()
            return JsonResponse({
                'status': 'success',
                'message': f'Presentation with ID {presentation_id} deleted successfully.'
            }, status=200) 
            
        except Presentation.DoesNotExist:
            return JsonResponse({
                'error': 'Presentation not found', 
                'status': 'error'
            }, status=404)

@method_decorator(csrf_exempt, name='dispatch')
class LivePresentationView(View):
   
    def patch(self, request):
        return self._update(request)

    def _update(self, request):

        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

        event_type = data.get('event_type','')
            
        channel_layer = get_channel_layer()    
        global_group_name = 'all_monitors'
            
        async_to_sync(channel_layer.group_send)(
            global_group_name,
                {
                    'type': 'send_monitor_message', 
                    'payload': {
                        'event_type': event_type
                    }
                }
            )

        return JsonResponse({
                'message': 'LivePresentation created successfully.'
        })

# Scene helpers
def get_slide_positions_prefetch():
    return Prefetch(
        'slideinsceneposition_set',
        queryset=SlideInScenePosition.objects.select_related('slide')
            .prefetch_related('slide__sections__parameter_sets__parameters')
            .order_by('position'),
    )


def serialize_scene(scene):
    # Tags splitten
    raw_tags = scene.tags or ''
    tag_list = [t.strip() for t in raw_tags.split(',') if t.strip()]

    slide_list = []
    for line in scene.slideinsceneposition_set.all():
        slide = serialize_slide(line.slide, position=line.position)
        slide_list.append(slide)

    return {
        "id": scene.id,
        "name": scene.name,
        "description": scene.description,
        "updated_at": scene.updated_at,
        "created_at": scene.created_at,
        "tags": tag_list,
        "slides": slide_list,
    }


# -- 2. Scene View -- 
@method_decorator(csrf_exempt, name='dispatch')
class SceneView(View): 

    def get(self, request):
        scenes = Scene.objects.prefetch_related(get_slide_positions_prefetch())
        return JsonResponse(
            {"scenes": [serialize_scene(scene) for scene in scenes]},
            safe=False,
        )

    def post(self, request, *args, **kwargs):
        try: 
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        
        # expected JSON-Format for "slide_positions" im POST-Request:
        # "slide_positions": [{"id": 1, "position": 1}, {"id": 2, "position": 3}, {"id": 2, "position": 4}]
        slide_data_list = data.get("slide_positions", [])
        
        scene = Scene.objects.create(
            name=data.get('name', 'Untitled Scene'),
            description=data.get('description', ''),
            tags=', '.join(data.get('tags', []))
        )

        for item in slide_data_list:
            slide_id = item.get("id")
            position = item.get("position")
            
            if slide_id is not None and position is not None:
                try:
                    slide = Slide.objects.get(id=slide_id)
                    SlideInScenePosition.objects.create(
                        scene=scene, 
                        slide=slide, 
                        position=position
                    )
                except Slide.DoesNotExist:
                    return JsonResponse({'error': f'Slide with id {slide_id} does not exist'}, status=400)

        return JsonResponse({"message": f"Scene '{scene.name}' created successfully.", "id": scene.id})


@method_decorator(csrf_exempt, name='dispatch')    
class SceneDetailView(View):

    def get(self, request, scene_id):
        try:
            scene = Scene.objects.prefetch_related(
                get_slide_positions_prefetch()
            ).get(id=scene_id)
        except Scene.DoesNotExist:
            return JsonResponse({'error': 'Scene not found', 'status': 'error'}, status=404)

        return JsonResponse(serialize_scene(scene))

    def patch(self, request, scene_id):
        return self._update(request, scene_id)
        
    def put(self, request, scene_id):
        return self._update(request, scene_id)

    def _update(self, request, scene_id):
        
        try:
            scene = Scene.objects.get(id=scene_id)
        except Scene.DoesNotExist:
            return JsonResponse({'error': 'Scene not found', 'status': 'error'}, status=404)
        
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON', 'status': 'error'}, status=400)
        
        scene.name = data.get('name', scene.name)
        scene.tags = ', '.join(data.get('tags', scene.tag_list))
        scene.updated_at = timezone.now()
        #slide_ids = data.get("slides", list(scene.slides.values_list('id', flat=True)))
        slide_data_list = data.get("slides", [])

        SlideInScenePosition.objects.filter(scene=scene).delete()
        
        for item in slide_data_list:
            slide_id = item.get("id")
            position = item.get("position")
            
            if slide_id is not None and position is not None:
                try:
                    slide = Slide.objects.get(id=slide_id)
                    SlideInScenePosition.objects.create(
                        scene=scene, 
                        slide=slide, 
                        position=position
                    )
                except Slide.DoesNotExist:
                    return JsonResponse({'error': f'Slide with id {slide_id} does not exist'}, status=400)

        try:
            scene.full_clean()
            scene.save()
            return JsonResponse({'status': 'success', 'id': scene.id, 'name': scene.name, 'updated_at': scene.updated_at, 'created_at': scene.created_at, 'tags': scene.tags})
       
        except ValidationError as e:
            return JsonResponse({'error': e.message_dict, 'status': 'error'}, status=400)
        
    def delete(self, request, scene_id):
        try:
            scene = Scene.objects.get(id=scene_id)
            scene.delete()
            return JsonResponse({'message': 'Scene deleted successfully', 'status': 'success'})
        except Scene.DoesNotExist:
            return JsonResponse({'error': 'Scene not found', 'status': 'error'}, status=404)

@method_decorator(csrf_exempt, name='dispatch')        
class SceneTagView(View): 
    
    def get(self, request, tag_name): 
        scenes = Scene.objects.filter(tags__icontains=tag_name)
        
        return JsonResponse([{
            'id': scene.id,
            'name': scene.name,
            'created_at': scene.created_at,
            'updated_at': scene.updated_at,
            'tags': scene.tag_list,
        } for scene in scenes], safe=False)
        
    def post(self, request, tag_name, scene_id):
        try: 
            scene = Scene.objects.get(id=scene_id)
            tags = scene.tag_list
            if tag_name not in tags:
                tags.append(tag_name)
                scene.tags = ', '.join(tags)
            scene.save()
            return JsonResponse({'message': 'Tag added successfully', 'status': 'success'})
        except Scene.DoesNotExist:
            return JsonResponse({'error': 'Scene not found', 'status': 'error'}, status=404)
        
    def delete(self, request, tag_name, scene_id):
        try:
            scene = Scene.objects.get(id=scene_id)
            tags = scene.tag_list
            if tag_name in tags:
                tags.remove(tag_name)
                scene.tags = ', '.join(tags)
            scene.save()
            return JsonResponse({'message': 'Tag removed successfully', 'status': 'success'})
        except Scene.DoesNotExist:
            return JsonResponse({'error': 'Scene not found', 'status': 'error'}, status=404)

# -- 3. Slide View --
@method_decorator(csrf_exempt, name='dispatch')
class SlideView(View):
   
    def get(self, request, *args, **kwargs):

        slides_queryset = Slide.objects.prefetch_related(
            'sections__parameter_sets__parameters'
        ).all()
        
        result =[serialize_slide(s) for s in slides_queryset]
    
        return JsonResponse(result, safe=False, status=200)
    
    def post(self, request, *args, **kwargs):

        try:
            
            # TODO: Also creates ParameterSet for sections which dont have any paramers.
            # Maybe thats also usefull in the future?
                
            data = json.loads(request.body)
            sections_data = data.get('sections', [])
            
            # If one db transaction fails, the whole operation is rolled back, ensuring data integrity
            with transaction.atomic():

                # Create a new Slide instance
                slide = Slide.objects.create(
                    name=data.get('name', 'Untitled Slide'),
                    width=data.get('width', 1920),
                    height=data.get('height', 1080),
                    tags=', '.join(data.get('tags', [])),
                    background=data.get('background', ''),
                )

                # Create all section instances in bulk
                section_objects = [
                    SlideSection(
                        slide=slide,
                        view_type=section_data.get('view_type'),
                        content=section_data.get('content'),
                        content_path=section_data.get('content_path'),
                        width_fraction=section_data.get('width_fraction', 1.0),
                        mode=section_data.get('mode', ''),
                        url_pattern=section_data.get('url_pattern', ''),
                        properties=section_data.get('properties', {}),
                    )
                    for section_data in sections_data
                ]
                SlideSection.objects.bulk_create(section_objects)

                # Create ParameterSet instances in bulk
                set_objects = [ ParameterSet(section=section_) for section_ in section_objects ]
                ParameterSet.objects.bulk_create(set_objects)

                # Build parameters
                parameters_bulk = []
                for pset, section_data in zip(set_objects, sections_data):
                    parameters_bulk.extend(build_parameters(pset, section_data.get('parameters', {})))

                # Create the parameters in bulk if there are any to create
                if parameters_bulk:
                    Parameter.objects.bulk_create(parameters_bulk)

                result = serialize_slide(slide, sections=section_objects)
                return JsonResponse({'slide': result}, status=201) 

        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)

@method_decorator(csrf_exempt, name='dispatch')    
class SlideDetailView(View):
            
    def get(self, request, slide_id):
        try:
            slide = Slide.objects.prefetch_related(
                'sections__parameter_sets__parameters'
            ).get(id=slide_id)
            response_data = serialize_slide(slide)
            return JsonResponse(response_data, status=200)
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)

    def patch(self, request, slide_id):
        return self._update(request, slide_id)
        
    def put(self, request, slide_id):
        return self._update(request, slide_id)
    
    def _update(self, request, slide_id):
        
        try:
            slide = Slide.objects.get(id=slide_id)
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)

        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON', 'status': 'error'}, status=400)

        sections_data = data.get('sections', [])

        slide.name = data.get('name', slide.name)
        slide.tags = ', '.join(data.get('tags', slide.tag_list))
        slide.updated_at = timezone.now()
        slide.background = data.get('background', slide.background)

        try:
            with transaction.atomic():
                slide.full_clean()
                slide.save()

                # 1. Update existing sections in one query
                keep_ids = []
                section_objects = []
                for section_data in sections_data:
                    section_id = section_data.get('id')
                    
                    if not section_id: # If the section does not exist yet
                        new_section = SlideSection.objects.create(slide=slide, **section_fields(section_data))
                        pset = ParameterSet.objects.create(section=new_section)
                        Parameter.objects.bulk_create(build_parameters(pset, section_data.get('parameters', {})))
                        keep_ids.append(new_section.id)
                        continue
                    keep_ids.append(section_id)
                    section_objects.append(SlideSection(id=section_id, slide=slide, **section_fields(section_data)))

                if section_objects:
                    SlideSection.objects.bulk_update(section_objects, [
                        'slide', 'view_type', 'content', 'content_path',
                        'width_fraction', 'mode', 'url_pattern', 'properties',
                    ])

                # 2. Replace parameters, only for sections that sent them
                for section_data in sections_data:
                    section_id = section_data.get('id')
                    if not section_id or 'parameters' not in section_data:
                        continue
                    pset, _ = ParameterSet.objects.get_or_create(section_id=section_id)
                    Parameter.objects.filter(parameter_set=pset).delete()
                    Parameter.objects.bulk_create(build_parameters(pset, section_data['parameters']))
            
                if 'sections' in data:  # a PATCH without sections (e.g. rename only) must not wipe them
                    SlideSection.objects.filter(slide=slide).exclude(id__in=keep_ids).delete()

            # 3. Reload so the response shows what's actually stored
            sections = SlideSection.objects.filter(slide=slide).prefetch_related('parameter_sets__parameters')

            result = serialize_slide(slide, sections=sections)
            return JsonResponse({'slide': result}, status=200) 

        except ValidationError as e:
            return JsonResponse({'error': e.message_dict, 'status': 'error'}, status=400)
  
    def delete(self, request, slide_id):
        try:
            slide = Slide.objects.get(id=slide_id)
            slide.delete()
            return JsonResponse({'message': 'Slide deleted successfully', 'status': 'success'})
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)
        
@method_decorator(csrf_exempt, name='dispatch')
class SlideThumbnailView(View):
    
    # Gets all slide thumnails, their id, last update, and size. Excludes slides without thumbnails.
    def get(self, request):
        rows = Slide.objects.exclude(thumbnail='').values('id', 'thumbnail', 'thumbnail_updated_at')
        slides = []
        for row in rows:
            name = row.pop('thumbnail')
            try:
                row['thumbnail_size'] = default_storage.size(name)
            except OSError:  # file is missing or can't be read
                row['thumbnail_size'] = None
            slides.append(row)

        return JsonResponse(slides, safe=False)


@method_decorator(csrf_exempt, name='dispatch')
class SlideThumbnailDetailView(View):
    
    def post(self, request, slide_id): 
        
        try: 
            slide = Slide.objects.get(id=slide_id)
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)
        
        upload = request.FILES.get('thumbnail')
        source = parse_datetime(request.POST.get('source_updated_at') or '')
        
        if upload is None or source is None:
            return JsonResponse({'error': 'thumbnail and source_updated_at are required', 'status': 'error'}, status=400)
        
        # Ensure the source datetime is timezone-aware
        if timezone.is_naive(source):
            source = timezone.make_aware(source)
        
        # Check if upload size exceeds the maximum allowed size
        if upload.size > MAX_THUMB_BYTES:
            return JsonResponse({'error': 'Thumbnail is too large', 'status': 'error'}, status=400)
        
        # Check that the upload is an image
        try: 
            with Image.open(upload) as img: 
                fmt, (width, height) = img.format, img.size
                img.verify()
        except Exception:
            return JsonResponse({'error': 'Uploaded file is not a valid image', 'status': 'error'}, status=400)
        
        # Check if the image format is supported
        if fmt not in THUMB_FORMATS or max(width, height) > MAX_THUMB_SIDE:
            return JsonResponse({'error': 'Unsupported image format or dimensions too large', 'status': 'error'}, status=400)
        
        # Check if the thumnail is outdated compared to the slides last update
        if _to_ms(source) < _to_ms(slide.updated_at):
            return JsonResponse({'error': 'Slide changed since thumbnail capture', 'status': 'error'}, status=409)
            
        old_name = slide.thumbnail.name or None        
        slide.thumbnail.save(f"thumb.{THUMB_FORMATS[fmt]}", upload, save=False)
        slide.thumbnail_updated_at = source
        
        Slide.objects.filter(pk=slide.id).update(
            thumbnail=slide.thumbnail.name,
            thumbnail_updated_at=source,
        )
        
        if old_name:
            slide.thumbnail.storage.delete(old_name)
            
        return JsonResponse({'status': 'success', **thumbnail_fields(slide)})
                  
@method_decorator(csrf_exempt, name='dispatch')
class TagView(View): 
    
    def get(self, request):
        # Get all unique tags from all slides
        unique_tags = set()
        for slide in Slide.objects.all():
            tags = slide.tag_list
            unique_tags.update(tags)

        for scene in Scene.objects.all():
            tags = scene.tag_list
            unique_tags.update(tags)

        return JsonResponse({'tags': list(unique_tags)})
    
@method_decorator(csrf_exempt, name='dispatch')
class SlideFilenameView(View):

    def get(self, request, name):
        name_exists = Slide.objects.filter(name=name).exists()
        return JsonResponse({'exists': name_exists})
    
    def patch(self, request, slide_id, name):
        try:
            slide = Slide.objects.get(id=slide_id)
            slide.name = name
            slide.save()
            return JsonResponse({'message': 'Slide renamed successfully', 'status': 'success'})
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)
    
@method_decorator(csrf_exempt, name='dispatch')        
class SlideTagView(View): 
    
    def get(self, request, tag_name): 
        slides = Slide.objects.filter(tags__icontains=tag_name)
        
        return JsonResponse([{
            'id': slide.id,
            'name': slide.name,
            'created_at': slide.created_at,
            'updated_at': slide.updated_at,
            'tags': slide.tag_list,
        } for slide in slides], safe=False)
        
    def post(self, request, tag_name, slide_id):
        try: 
            slide = Slide.objects.get(id=slide_id)
            tags = slide.tag_list
            if tag_name not in tags:
                tags.append(tag_name)
                slide.tags = ', '.join(tags)
            slide.save()
            return JsonResponse({'message': 'Tag added successfully', 'status': 'success'})
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)
        
    def delete(self, request, tag_name, slide_id):
        try:
            slide = Slide.objects.get(id=slide_id)
            tags = slide.tag_list
            if tag_name in tags:
                tags.remove(tag_name)
                slide.tags = ', '.join(tags)
            slide.save()
            return JsonResponse({'message': 'Tag removed successfully', 'status': 'success'})
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)
        
class InteractiveSlidesView(View):
    
    def get(self, request):
        interactive_slides = Slide.objects.filter(
            sections__mode='interactive'
        ).distinct().prefetch_related('sections__parameter_sets__parameters')

        result = [serialize_slide(slide) for slide in interactive_slides]
        return JsonResponse(result, safe=False)
        
# -- 4. Slide Sections --

@method_decorator(csrf_exempt, name='dispatch')
class SlideSectionView(View):
    
    def get(self, request, slide_id):
        try:
            sections = SlideSection.objects.filter(slide_id=slide_id) \
                .prefetch_related('parameter_sets__parameters')
            sections_data = [serialize_section(s) for s in sections]
            return JsonResponse(sections_data, safe=False)
        
        except SlideSection.DoesNotExist:
            return JsonResponse({'error': 'Slide sections not found for the provided Slide ID', 'status': 'error'}, status=404)
    
    def post(self, request, slide_id):
        
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON', 'status': 'error'}, status=400)

        try:
            slide = Slide.objects.get(id=slide_id)
        except Slide.DoesNotExist:
            return JsonResponse({'error': 'Slide not found', 'status': 'error'}, status=404)

        section = SlideSection.objects.create(
            slide=slide,
            view_type=data.get('view_type'),
            content=data.get('content', ''),
            content_path=data.get('content_path', ''),
            width_fraction=data.get('width_fraction', 1.0),
            mode=data.get('mode', ''),
            url_pattern=data.get('url_pattern', ''),
            properties=section_data.get('properties', {}),
        )

        return JsonResponse({
            'message': 'Slide section created successfully',
            'status': 'success',
            'section_id': section.id,
        })
        
@method_decorator(csrf_exempt, name='dispatch')
class SectionImageView(View):
    
    def get(self, request): 
        
        # Get all Section Images, their id, last update, and size, and wether they are used in any SlideSection. 
        
        rows = os.listdir(default_storage.path(IMAGE_FOLDER))
        images = []
        for name in rows: 
            try:
                size = default_storage.size(f"{IMAGE_FOLDER}/{name}")
                last_modified = default_storage.get_modified_time(f"{IMAGE_FOLDER}/{name}")
                is_used = SlideSection.objects.filter(content_path__icontains=name).exists()
                images.append({
                    'name': name,
                    'size': size,
                    'last_modified': last_modified,
                    'is_used': is_used
                })
            except OSError:
                continue  # Skip files that can't be accessed
            
        return JsonResponse(images, safe=False)  

    def post(self, request):
        
        # Get the uploaded image file from the request
        upload = request.FILES.get('image')
        
        if upload is None:
            return JsonResponse({'error': 'image is required'}, status=400)
        if upload.size > MAX_IMAGE_BYTES:
            return JsonResponse({'error': 'Image is too large'}, status=400)

        try:
            with Image.open(upload) as img:
                fmt = img.format # Get the image format (e.g., JPEG, PNG)
                img.verify() # Verifies that the file is an image and not corrupted
                
        except Exception:
            return JsonResponse({'error': 'Not a valid image'}, status=400)

        if fmt not in IMAGE_FORMATS:
            return JsonResponse({'error': 'Unsupported image format'}, status=400)

        name = default_storage.save(f'section_images/{uuid4().hex}.{IMAGE_FORMATS[fmt]}', upload)
        return JsonResponse({'path': default_storage.url(name)}, status=201)
    
# -- 5. Interactive Slides and Parameter ---

# a small helper function to get all slides with sections of view_type 'ipanel'
def ipanel_slides():
    slides = Slide.objects.filter(sections__view_type ='ipanel').distinct().prefetch_related('sections__parameter_sets__parameters')
    return slides

class InteractivePanelsView(View): 
    
    def get(self, request):
        
        interactive_panels = ipanel_slides()
        result = [serialize_slide(slide) for slide in interactive_panels]
        
        return JsonResponse(result, safe=False)
        
class InteractivePanelsDetailView(View): 
    
    def get(self, request, slide_id): 
        
        try:
            ipslides = ipanel_slides().all() #  All slides with sections of view_type 'ipanel'
            # Iterate all slides and check wether one of their sections 'interactive' has properties {"targetSlide: <slide_id>"}
            ipanels = []
            for slide in ipslides:
                for section in slide.sections.filter(view_type='ipanel'): 
                    
                    section_content = None
                    try: 
                        section_content = json.loads(section.content)
                        target_slide = int(section_content.get('targetSlide'))
                        target_section = int(section_content.get('targetSection'))
                    except:
                        section_content = None
                        target_slide = None
                        target_section = None
                    
                    if section_content is not None and target_slide is not None and target_slide == slide_id: 
                        ipanels.append({
                            'slide_id': slide.id,
                            'section_id': section.id,
                            'target_slide_id': target_slide,
                            'target_section_id': target_section
                        })
            return JsonResponse(ipanels, safe=False)
        except: 
            return JsonResponse({'error': f'Error fetching interactive panels for provided Slide {slide.id}', 'status': 'error'}, status=404)
            

@method_decorator(csrf_exempt, name='dispatch')
class ParameterSnapshotView(View):
    
    def get(self, request, section_id):
        
        try:
            snapshots = ParameterSnapshot.objects.filter(section_id=section_id).select_related('creator', 'parameters')
        except ParameterSnapshot.DoesNotExist:
            return JsonResponse({'error': 'ParameterSnapshots not found for the provided Section ID', 'status': 'error'}, status=404)

        return JsonResponse([{
            'id': snapshot.id,
            'name': snapshot.name,
            'description': snapshot.description,
            'created_at': snapshot.created_at,
            'creator': {
                'id': snapshot.creator.id if snapshot.creator else None,
                'username': snapshot.creator.name if snapshot.creator else None
            },
            'parameters': serialize_parameters(snapshot.parameters) if snapshot.parameters else None
        } for snapshot in snapshots], safe=False)
        
@method_decorator(csrf_exempt, name='dispatch')
class ParameterSnapshotDetailView(View):
    
    def get(self, request, snapshot_id):
        try:
            snapshot = ParameterSnapshot.objects.select_related('creator', 'parameters').get(id=snapshot_id)
        except ParameterSnapshot.DoesNotExist:
            return JsonResponse({'error': 'ParameterSnapshot not found', 'status': 'error'}, status=404)

        return JsonResponse({
            'id': snapshot.id,
            'name': snapshot.name,
            'description': snapshot.description,
            'created_at': snapshot.created_at,
            'creator': {
                'id': snapshot.creator.id if snapshot.creator else None,
                'username': snapshot.creator.name if snapshot.creator else None
            },
            'parameters': serialize_parameters(snapshot.parameters) if snapshot.parameters else None
        }, safe=False)

@method_decorator(csrf_exempt, name='dispatch')
class ParameterSetView(View):
    
    def get(self, request):

        parameter_sets = ParameterSet.objects.prefetch_related('parameters').all()

        result = []
        for parameter_set in parameter_sets: 
            result.append({
                'section_id': parameter_set.section_id,
                'parameters': serialize_parameters(parameter_set),
            })
    
        return JsonResponse(result, safe=False, status=200)
 
@method_decorator(csrf_exempt, name='dispatch')
class ParameterSetDetailView(View):
    
    def get(self, request, section_id):
        try:
            parameter_set = ParameterSet.objects.prefetch_related('parameters').get(section_id=section_id)
        except ParameterSet.DoesNotExist:
            return JsonResponse({'error': 'ParameterSet not found for the provided Section ID', 'status': 'error'}, status=404)

        return JsonResponse({
            'section_id': section_id,
            'parameters': serialize_parameters(parameter_set),
        })          

@method_decorator(csrf_exempt, name='dispatch')
class GlobalParametersView(View):
    
    def get(self, request):

        # we need this later
        global_parameters = GlobalParameter.objects.prefetch_related('connected_slide_parameters').all()

        result = []
        for global_parameter in global_parameters: 
            result.append({
                 'id': global_parameter.id,
                 'active': global_parameter.active,
                 'current_value': global_parameter.current_value,
                 'name': global_parameter.name,
                 'description': global_parameter.description,
                 'ptype': global_parameter.ptype,
                 'connect_all': global_parameter.connect_all,
                 'pvalues': global_parameter.pvalues,
                 "connected_slide_parameters": [connected_slide_parameter.id for connected_slide_parameter in global_parameter.connected_slide_parameters.all()]
            })
    
        return JsonResponse(result, safe=False, status=200)

    def post(self, request):

        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return JsonResponse({"error": "Invalid JSON"}, status=400)

        global_parameter_pvalues = data.get("pvalues", [])
        if not isinstance(global_parameter_pvalues, list) or not all(
            isinstance(value, str) for value in global_parameter_pvalues
        ):
            return JsonResponse({"error": "pvalues must be a list of strings"}, status=400)

        global_parameter_description = data.get("description","")

        global_parameter_connected_slide_parameters = data.get("connected_slide_parameters", [])
        if not isinstance(global_parameter_connected_slide_parameters, list):
            return JsonResponse({"error": "'connected_slide_parameters' must be a list of slide parameter ids"}, status=400)

        with transaction.atomic():
            global_parameter = GlobalParameter.objects.create(name=data["name"], description=global_parameter_description, ptype=data["ptype"], pvalues=global_parameter_pvalues, connect_all=data["connect_all"], active=data["active"], current_value=data["current_value"])
            global_parameter.connected_slide_parameters.set(global_parameter_connected_slide_parameters)

        return JsonResponse({"message": f"GlobalParameter '{global_parameter.name}' created successfully.", "id": global_parameter.id})

    def delete(self, request):
        GlobalParameter.objects.all().delete()
        return JsonResponse({"response": "deleted all global parameters"}, status=200)


@method_decorator(csrf_exempt, name='dispatch')    
class GlobalParametersDetailView(View):
            
    def get(self, request, parameter_id):
        return JsonResponse({'error': 'Not implemented'}, status=404)

    def patch(self, request, parameter_id):
        return self._update(request, parameter_id)
        
    def put(self, request, parameter_id):
        return self._update(request, parameter_id)

    def _update(self, request, parameter_id):
        try:
            global_parameter = GlobalParameter.objects.get(id=parameter_id)
        except GlobalParameter.DoesNotExist:
            return JsonResponse({'error': 'Global parameter not found', 'status': 'error'}, status=404)
        
        try:
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON', 'status': 'error'}, status=400)
        
        global_parameter.name = data.get('name', global_parameter.name)
        global_parameter.active = data.get('active', global_parameter.active)
        global_parameter.current_value = data.get('current_value', global_parameter.current_value)
        global_parameter.description = data.get('description', global_parameter.description)
        global_parameter.ptype = data.get('ptype', global_parameter.ptype)
        global_parameter.connect_all = data.get('connect_all', global_parameter.connect_all)
#  connected_slide_parameters: number[];
        global_parameter_pvalues = data.get("pvalues", global_parameter.pvalues)
        if not isinstance(global_parameter_pvalues, list) or not all(
            isinstance(value, str) for value in global_parameter_pvalues
        ):
            return JsonResponse({"error": "pvalues must be a list of strings"}, status=400)
        global_parameter.pvalues = global_parameter_pvalues

        # hier kracht es wenn full_clean angeschaltet ist.
        try:
            #global_parameter.full_clean()
            global_parameter.save()
            return JsonResponse({'status': 'success', 'id': global_parameter.id, 'name': global_parameter.name})
       
        except ValidationError as e:
            return JsonResponse({'error': e.message_dict, 'status': 'error'}, status=400)


    def delete(self, request, parameter_id):
        try:
            globparam = GlobalParameter.objects.get(id=parameter_id)
            globparam.delete()
            return JsonResponse({
                'status': 'success',
                'message': f'Global parameter with ID {parameter_id} deleted successfully.'
            }, status=200) 
            
        except GlobalParameter.DoesNotExist:
            return JsonResponse({
                'error': 'Global parameter not found', 
                'status': 'error'
            }, status=404)

@method_decorator(csrf_exempt, name='dispatch')
class ParameterJSONView(View): 
    
    def get(self, request):
        global_params = GlobalParameter.objects.all()
        default_params = ParameterSet.objects.all()
        serialized_params = serialize_parameters_json(global_params, default_params)
        return JsonResponse(serialized_params, safe=False)
        
        
@method_decorator(csrf_exempt, name='dispatch')
class MapLayerView(View): 
    
    def get(self, request):
        layers = Layer.objects.all()
        
        return JsonResponse([{
            'id': layer.id,
            'name': layer.name,
            'filetype': layer.filetype,
            'path': layer.path,
            'marker': json.loads(layer.marker) if layer.marker else None,
            'vectorType' : layer.vector_type
        } for layer in layers], safe=False) 
        
        
    def post(self, request):
       
        uploaded_file = request.FILES.get('file')
        
        if uploaded_file is None:
            return JsonResponse({'error': 'No file provided', 'status': 'error'}, status=400)

        name = request.POST.get('name') or uploaded_file.name
        marker = request.POST.get('marker')
        # section = request.POST.get('section')
        section_id = request.POST.get('section_id')
        try: 
            section = SlideSection.objects.get(id=section_id)
        except SlideSection.DoesNotExist:
            return JsonResponse({'error': 'SlideSection not found', 'status': 'error'}, status=404)
        
        filetype = ('geojson' if name.endswith('.geojson')
                    else 'gpkg' if name.endswith('.gpkg')
                    else 'unknown')
        
        vector_type = request.POST.get('vectorType')
        layer = Layer.objects.create(name=name, filetype=filetype, marker=marker, section=section, vector_type=vector_type)
        layer.file.save(name, uploaded_file)
        layer.path = layer.file.url
        
        layer.save()
        
        return JsonResponse({
            'message': 'Layer created successfully',
            'status': 'success',
            'layer_id': layer.id,
            'path': layer.path,
            'filetype': layer.filetype,
        })       
        
@method_decorator(csrf_exempt, name='dispatch')
class MapLayerDetailsView(View): 
    
    def get(self, request, layer_id): 
        
        try: 
            layer = Layer.objects.get(id=layer_id)
        except:
            return JsonResponse({'error': 'Layer not found', 'status': 'error'}, status=404)
        
        return JsonResponse({
            'id': layer.id,
            'name': layer.name,
            'filetype': layer.filetype,
            'path': layer.path,
            'vectorType': layer.vector_type,
            'marker': JSON.loads(layer.marker) if layer.marker else None,})


# -- 6. Slideshow View -- 
@method_decorator(csrf_exempt, name='dispatch')
class SlideshowView(View): 
    
    def get(self, request):
        # Wir prefetchen die Zwischentabelle (sortiert nach Position) 
        # und holen direkt die A-Objekte samt ihren Sections mit.
        prefetch_through = Prefetch(
            'slideinslideshowposition_set',
            queryset=SlideInSlideshowPosition.objects.select_related('slide')
                .prefetch_related('slide__sections__parameter_sets__parameters')
        )
        
        slideshows = Slideshow.objects.prefetch_related(prefetch_through).all()

        slideshow_list = []
        for slideshow in slideshows:

            slide_list = []
            for line in slideshow.slideinslideshowposition_set.all():
                slide = serialize_slide(line.slide, position=line.position)
                slide_list.append(slide)

            slideshow_list.append({
                "id": slideshow.id,
                "name": slideshow.name,
                "description": slideshow.description,
                "updated_at": slideshow.updated_at,
                "created_at": slideshow.created_at,
                "slides": slide_list  
            })

        return JsonResponse({"slideshows": slideshow_list}, safe=False)


    def post(self, request, *args, **kwargs):
        try: 
            data = json.loads(request.body)
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON'}, status=400)
        
        # expected JSON-Format for "slide_positions" im POST-Request:
        # "slide_positions": [{"id": 1, "position": 1}, {"id": 2, "position": 3}, {"id": 2, "position": 4}]
        slide_data_list = data.get("slide_positions", [])
        
        slideshow = Slideshow.objects.create(
            name=data.get('name', 'Untitled Slideshow'),
            description=data.get('description', '')
        )

        for item in slide_data_list:
            slide_id = item.get("id")
            position = item.get("position")
            
            if slide_id is not None and position is not None:
                try:
                    slide = Slide.objects.get(id=slide_id)
                    SlideInSlideshowPosition.objects.create(
                        slideshow=slideshow, 
                        slide=slide, 
                        position=position
                    )
                except Slide.DoesNotExist:
                    return JsonResponse({'error': f'Slide with id {slide_id} does not exist'}, status=400)

        return JsonResponse({"message": f"Slideshow '{slideshow.name}' created successfully.", "slideshow_id": slideshow.id})


@method_decorator(csrf_exempt, name='dispatch')    
class SlideshowDetailView(View):
            
    def get(self, request, slideshow_id):
        try:
            slideshow = Slideshow.objects.prefetch_related('slides__sections__parameter_sets__parameters').get(id=slideshow_id)
        except Slideshow.DoesNotExist:
            return JsonResponse({'error': 'Slideshow not found', 'status': 'error'}, status=404)
        
        response_data = {
            'id': slideshow.id,
            'name': slideshow.name,
            'created_at': slideshow.created_at,
            'updated_at': slideshow.updated_at,
            'tags': slideshow.tag_list,
            'slides': [{
                'id': slide.id,
                'name': slide.name,
                'created_at': slide.created_at,
                'updated_at': slide.updated_at,
                'width': slide.width,
                'height': slide.height,
                'tags': slide.tag_list,
                'sections': [serialize_section(s) for s in slide.sections.all()],
            } for slide in slideshow.slides.all()],
        }
        return JsonResponse(response_data)

    def patch(self, request, slideshow_id):
        return self._update(request, slideshow_id)
        
    def put(self, request, slideshow_id):
        return self._update(request, slideshow_id)

    def _update(self, request, slideshow_id):
        try:
            slideshow = Slideshow.objects.get(id=slideshow_id)
        except Slideshow.DoesNotExist:
            return JsonResponse({'error': 'Slideshow not found', 'status': 'error'}, status=404)

        try:
            # JSON-Daten aus dem Vue-Frontend auslesen
            data = json.loads(request.body)
            slide_data = data.get("slide_positions", []) # Erwartet: [{"slide_id": "...", "position": 0}, ...]
            slideshow_name = data.get("name", "")
        except json.JSONDecodeError:
            return JsonResponse({'error': 'Invalid JSON data', 'status': 'error'}, status=400)

        with transaction.atomic():
            # delete old positions
            SlideInSlideshowPosition.objects.filter(slideshow=slideshow).delete()

            # new positions
            new_positions = []
            for item in slide_data:
                slide_id = item.get('slide_id')
                position = item.get('position')

                if slide_id is None or position is None:
                    return JsonResponse({'error': 'Missing slide_id or position', 'status': 'error'}, status=400)

                try:
                    slide = Slide.objects.get(id=slide_id)
                    new_positions.append(
                        SlideInSlideshowPosition(
                            slideshow=slideshow,
                            slide=slide,
                            position=position
                        )
                    )
                except Slide.DoesNotExist:
                    # Automatischer Rollback durch transaction.atomic()
                    return JsonResponse({'error': f'Slide with ID {slide_id} not found', 'status': 'error'}, status=400)

            # Bulk-insert forr max performance
            SlideInSlideshowPosition.objects.bulk_create(new_positions)

        # 4. Erfolgsantwort: Wir geben direkt das aktualisierte Objekt (wie im GET) zurück
        # Dazu holen wir die Präsentation frisch mit den neuen Verknüpfungen aus der DB
        updated_slideshow = Slideshow.objects.prefetch_related('slides').get(id=slideshow_id)
        updated_slideshow.name = slideshow_name
        updated_slideshow.save()

        return JsonResponse({
            'status': 'success',
            'message': 'Order updated successfully',
            'slideshow': {
                'id': updated_slideshow.id,
                'name': updated_slideshow.name,
                'description': updated_slideshow.description,
                'created_at': updated_slideshow.created_at,
                'updated_at': updated_slideshow.updated_at,
                'slides': [{
                    'id': slide.id,
                    'name': slide.name
                } for slide in updated_slideshow.slides.all()]
            }
        }, status=200)

    def delete(self, request, slideshow_id):
        try:
            slideshow = Slideshow.objects.get(id=slideshow_id)
            slideshow.delete()
            return JsonResponse({'message': 'Slideshow deleted successfully', 'status': 'success'})
        except Slideshow.DoesNotExist:
            return JsonResponse({'error': 'Slideshow not found', 'status': 'error'}, status=404)
        
