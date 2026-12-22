--[[
  Wirewalk budget tagging for Slurm (job_submit/lua).

  Attaches license tokens to jobs so the budget governor (wwslurm gov) can
  hold them back when storage is saturated or the site is near its power cap.

    slurm.conf:  JobSubmitPlugins=lua
                 Licenses=io_gpfs0:100,power_kw:800

  Power: every job in a listed partition carries its estimated draw in kW.
  Storage: a job carries I/O tokens when its partition has a default, or when
  the user says so in the comment:  --comment "io=heavy"  or  --comment "io=25".
  "io=none" opts a job out. A job that already names the license is left alone.
]]

local POWER = {
   license    = "power_kw",
   node_kw    = 0.6,           -- chassis, CPUs, memory, fans
   gpu_kw     = 0.4,           -- per GPU at load
   partitions = { gpu = true } -- only these partitions are budgeted
}

local IO = {
   license     = "io_gpfs0",
   heavy       = 10,           -- tokens for --comment io=heavy
   light       = 2,            -- tokens for --comment io=light
   max         = 50,           -- cap on a user-supplied number
   per_partition = { }         -- e.g. { ingest = 10 } to tag a whole partition
}

local function is_set(v)
   return v ~= nil and v ~= slurm.NO_VAL and v ~= slurm.NO_VAL16 and v ~= slurm.NO_VAL64
end

local function gpus_in(spec)
   -- "gres/gpu:4", "gres/gpu:a100:4", "gres/gpu=4", "gpu:2"; several comma separated
   local total = 0
   if spec == nil then return 0 end
   for item in string.gmatch(spec, "[^,]+") do
      if string.find(item, "gpu") then
         local n = string.match(item, "[:=](%d+)$")
         total = total + (tonumber(n) or 1)
      end
   end
   return total
end

local function has_license(licenses, name)
   if licenses == nil then return false end
   for item in string.gmatch(licenses, "[^,;]+") do
      if string.match(item, "^%s*([^:%s]+)") == name then return true end
   end
   return false
end

local function add_license(job_desc, name, count)
   if count <= 0 or has_license(job_desc.licenses, name) then return end
   local item = string.format("%s:%d", name, count)
   if job_desc.licenses == nil or job_desc.licenses == "" then
      job_desc.licenses = item
   else
      job_desc.licenses = job_desc.licenses .. "," .. item
   end
end

local function partition_of(job_desc, part_list)
   if job_desc.partition ~= nil then
      return string.match(job_desc.partition, "^[^,]+")
   end
   for name, part in pairs(part_list) do
      if part.flag_default == 1 then return name end
   end
   return nil
end

function slurm_job_submit(job_desc, part_list, submit_uid)
   local part = partition_of(job_desc, part_list)
   local nodes = 1
   if is_set(job_desc.min_nodes) and job_desc.min_nodes > 0 then nodes = job_desc.min_nodes end

   if part ~= nil and POWER.partitions[part] then
      local gpus = gpus_in(job_desc.tres_per_job) + gpus_in(job_desc.tres_per_node) * nodes
      local kw = math.ceil(nodes * POWER.node_kw + gpus * POWER.gpu_kw)
      add_license(job_desc, POWER.license, kw)
   end

   local want = nil
   if job_desc.comment ~= nil then
      want = string.match(job_desc.comment, "io=(%w+)")
   end
   local tokens = 0
   if want == "none" then
      tokens = 0
   elseif want == "heavy" then
      tokens = IO.heavy
   elseif want == "light" then
      tokens = IO.light
   elseif want ~= nil and tonumber(want) ~= nil then
      tokens = math.min(IO.max, math.floor(tonumber(want)))
   elseif part ~= nil and IO.per_partition[part] ~= nil then
      tokens = IO.per_partition[part]
   end
   add_license(job_desc, IO.license, tokens)

   return slurm.SUCCESS
end

function slurm_job_modify(job_desc, job_rec, part_list, modify_uid)
   return slurm.SUCCESS
end

return slurm.SUCCESS
