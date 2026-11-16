function txwtf.core.objects_from_ids(obj_ids, depth)
   -- Get objects from a list of object ids with a fixed depth for
   -- each object.
   local depths = {}
   for i=1,txwtf.core.tablelength(obj_ids) do
      table.insert(depths, depth)
   end
   return txwtf.core.getobjs(obj_ids, depths)
end
